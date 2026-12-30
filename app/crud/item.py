from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import judge
from app.decide import ALIASES, MAX_ATTEMPTS, STATUS, Env, decide, offloaded, parse_prefixes
from app.models import Item, State
from app.schemas.item import ItemCreate, ItemPatch

PENDING = ("queued", "waiting")
# Past the plugin's 15-min agent timeout. A run whose end never arrives (a cron another plugin
# answers, a gateway restart mid-run) would otherwise stay running forever.
# shortcut: measured from created_at (no started_at column). A drain only calls /next between
# replays, but a second drain could close a long-held item mid-replay: the run still completes,
# only its status says skipped. Add started_at (with Alembic) if that shows up.
STALE_RUN = timedelta(hours=1)


def get_state(db: Session) -> State:
    state = db.get(State, 1)
    if state is None:
        state = State(id=1, gaming=False, cloud_allowed=False, offload=False)
        db.add(state)
        db.flush()
    return state


def set_state(db: Session, fields: dict) -> State:
    state = get_state(db)
    for k, v in fields.items():
        setattr(state, k, v)
    db.commit()
    return state


def create_item(db: Session, data: ItemCreate, now: datetime) -> Item:
    text, fields = parse_prefixes(data.text)
    if "offload" in fields:
        get_state(db).offload = fields.pop("offload")
    item = Item(**data.model_dump(exclude={"text"}), text=text, created_at=now, **fields)
    if data.origin == "heartbeat":
        # Runs now or never: a heartbeat held through a game is stale, so it skips after
        item.expires_at = now
    db.add(item)
    db.flush()
    return item


def get_item(db: Session, item_id: int) -> Item | None:
    return db.get(Item, item_id)


def list_items(db: Session, status: str | None) -> list[Item]:
    q = select(Item).order_by(Item.id)
    if status:
        q = q.where(Item.status == status)
    return list(db.scalars(q))


def patch_item(db: Session, item: Item, data: ItemPatch) -> Item:
    fields = data.model_dump(exclude_unset=True)
    if fields.get("model"):
        fields["model"] = ALIASES.get(fields["model"], fields["model"])
    for k, v in fields.items():
        setattr(item, k, v)
    db.commit()
    return item


def _absorb(newest: Item, cut: list[Item]) -> None:
    """Older messages go in front of the newest, oldest first; their prefixes carry over."""
    newest.text = "\n\n".join([i.text for i in cut] + [newest.text])
    newest.priority = max([newest.priority] + [i.priority for i in cut])
    for i in cut:
        newest.difficulty = newest.difficulty or i.difficulty
        newest.model = newest.model or i.model


def apply_cuts(db: Session, session_key: str, now: datetime) -> None:
    pending = list(db.scalars(
        select(Item).where(Item.session_key == session_key, Item.status.in_(PENDING)).order_by(Item.id)
    ))
    cut = []
    for old in pending[:-1]:
        action, reason = decide(old, Env(now, newer_in_session=True))
        old.status, old.reason = STATUS[action], reason
        if action == "cut":
            cut.append(old)
    if cut:
        _absorb(pending[-1], cut)


def _env(db: Session, item: Item, now: datetime) -> Env:
    state = get_state(db)
    newer = db.scalar(select(Item.id).where(
        Item.session_key == item.session_key, Item.id > item.id, Item.status.in_(PENDING)
    ).limit(1))
    return Env(now, state.gaming, state.cloud_allowed, newer is not None, state.offload)


def step(db: Session, item: Item, now: datetime) -> str:
    """Decide the item and move it to the action's status. Returns the action."""
    env = _env(db, item, now)
    action, reason = decide(item, env)
    if action == "run":
        # Pinned on the item so the plugin's model override and the drain see the twin. No judge:
        # it would load the GPU the offload is keeping free.
        if env.offload:
            item.model = offloaded(item.run_model)
        # Judge only when nothing chose the model, and only for a turn that runs now
        if item.difficulty is None and item.model is None:
            item.difficulty = judge.pick_difficulty(item.text)
        item.attempts += 1
    item.status, item.reason = STATUS[action], reason
    return action


def close_stale(db: Session, now: datetime) -> None:
    stale = db.scalars(select(Item).where(Item.status == "running", Item.created_at < now - STALE_RUN))
    for item in stale:
        # skipped, not failed: the run may well have finished, and failed pages LeoQueueItemFailed
        item.status, item.reason = "skipped", "no run end reported"


def next_runnable(db: Session, now: datetime) -> Item | None:
    close_stale(db, now)
    for key in db.scalars(select(Item.session_key).where(Item.status.in_(PENDING)).distinct()):
        apply_cuts(db, key, now)
    waiting = db.scalars(select(Item).where(Item.status.in_(PENDING)).order_by(Item.id))
    found = next((i for i in waiting if step(db, i, now) == "run"), None)
    db.commit()
    return found


def finish(db: Session, item: Item, ok: bool, reason: str = "") -> Item:
    # agent_end and the drain both report a replayed run; the first report wins
    if item.status != "running":
        return item
    if ok:
        item.status, item.reason = "done", reason or None
    else:
        # Back in line for the drain; decide fails it once attempts run out
        item.status = "failed" if item.attempts >= MAX_ATTEMPTS else "waiting"
        item.reason = reason or "failed"
    db.commit()
    return item


def session_running(db: Session, session_key: str) -> list[Item]:
    """The session's running items, newest first."""
    return list(db.scalars(
        select(Item).where(Item.session_key == session_key, Item.status == "running").order_by(Item.id.desc())
    ))


def end_session(db: Session, session_key: str, ok: bool, reason: str = "") -> Item | None:
    """Finish the newest running item; older ones (a /new that started no run) were superseded."""
    newest, *older = session_running(db, session_key) or [None]
    for item in older:
        item.status, item.reason = "done", "superseded"
    return finish(db, newest, ok, reason) if newest else None


def counts_by_status(db: Session) -> dict[str, int]:
    return dict(db.execute(select(Item.status, func.count()).group_by(Item.status)).all())
