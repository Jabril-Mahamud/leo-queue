from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import judge
from app.crud.item import PENDING, get_state, session_running
from app.decide import (
    JOB_TTL,
    MAX_ATTEMPTS,
    REASSIGN,
    TASK_MAX,
    Env,
    Spawn,
    admit_child,
    classify,
    mutiny_verdict,
    next_worker,
    plain_model,
    tier,
)
from app.models import Child, Item, Job
from app.schemas.job import ChildCreate, ChildDecision, ChildEnded, ChildFinal, ChildSpawned

OPEN_CHILD = ("admitted", "running")
RESULT_MAX = 2000


def _retry_closed(db: Session, retry: Child, verdict: str) -> None:
    """A retry that will never run: its original says why, and its queue item stops waiting."""
    db.get(Child, retry.retry_of).final = verdict
    item = db.get(Item, retry.item_id)
    if item and item.status in PENDING:
        item.status, item.reason = "skipped", verdict


def expire_jobs(db: Session, now: datetime) -> None:
    for job in db.scalars(select(Job).where(Job.status == "open", Job.expires_at <= now)):
        job.status, job.reason = "expired", "ttl"
        for child in job.children:
            # Running children keep their status: their timeout ends by expiry and subagent_ended reports it
            if child.status == "admitted":
                child.status, child.ended_at = "expired", now
                if child.retry_of:
                    _retry_closed(db, child, "retry expired")


def _find_job(db: Session, parent: str, now: datetime) -> tuple[Job | None, int]:
    """The job a spawn from `parent` belongs to, and the new child's depth."""
    # A known child session stays in its own job whatever its status: a child of a cancelled or
    # expired job must not escape by opening a fresh job as an orchestrator
    as_child = db.scalar(select(Child).where(Child.child_session_key == parent).order_by(Child.id.desc()))
    if as_child:
        return as_child.job, as_child.depth + 1
    # The orchestrator's latest unexpired job, cancelled included, so a cancel holds until its expiry
    job = db.scalar(select(Job).where(
        Job.orchestrator_session_key == parent, Job.expires_at > now
    ).order_by(Job.id.desc()))
    return job, 1


def _open_job(db: Session, data: ChildCreate, now: datetime) -> Job:
    running = session_running(db, data.parent_session_key)
    objective = data.label or data.task_name or data.task.strip().split("\n", 1)[0]
    job = Job(
        orchestrator_session_key=data.parent_session_key,
        root_item_id=running[0].id if running else None,
        objective=objective[:200] or None,
        created_at=now,
        expires_at=now + JOB_TTL,
    )
    db.add(job)
    db.flush()
    return job


def _admitted(child: Child) -> ChildDecision:
    return ChildDecision(action="admit", reason="ok", job_id=child.job_id, child_id=child.id,
                         run_timeout_s=child.run_timeout_s, model=child.model)


def _existing(db: Session, key: str) -> Child | None:
    return db.scalar(select(Child).where(Child.idempotency_key == key))


def _running(db: Session) -> tuple[str | None, int]:
    """The local model an open child holds, and how many open children are on cloud."""
    models = [c.model for c in db.scalars(select(Child).where(Child.status.in_(OPEN_CHILD))) if c.model]
    local = next((m for m in models if tier(m) == "local"), None)
    return local, sum(tier(m) == "cloud" for m in models)


def _worker(data: ChildCreate, env: Env) -> str | None:
    """The parent's pick, else the judge's. None leaves it to assign() (the default)."""
    if data.model:
        return plain_model(data.model)
    # The judge runs on the GPU: not during a game or an offload
    return None if env.gaming or env.offload else judge.pick_worker(data.task, env.cloud_allowed)


def _refusal_stands(job: Job, task: str) -> Child | None:
    """A child of this job that refused this exact task for a reason that isn't reassigned."""
    return next((c for c in job.children if c.task == task[:TASK_MAX]
                 and c.refusal not in (None, "none", *REASSIGN)), None)


def admit(db: Session, data: ChildCreate, now: datetime) -> ChildDecision:
    if child := _existing(db, data.idempotency_key):
        return _admitted(child)
    expire_jobs(db, now)
    job, depth = _find_job(db, data.parent_session_key, now)
    if job is None:
        job = _open_job(db, data, now)
    if stood := _refusal_stands(job, data.task):
        db.commit()
        # Respawning the same task on another model would be overriding the refusal by hand
        return ChildDecision(action="refuse", job_id=job.id,
                             reason=f"{stood.refused_by} declined this task ({stood.refusal}); tell the user")
    state = get_state(db)
    env = Env(now, state.gaming, state.cloud_allowed, offload=state.offload)
    local, cloud = _running(db)
    spawn = Spawn(depth, len(job.children), _worker(data, env), data.run_timeout_s, local, cloud)
    action, reason, timeout, model = admit_child(job, spawn, env)
    if action == "refuse":
        db.commit()  # keeps a newly opened job and any expiries
        return ChildDecision(action="refuse", reason=reason, job_id=job.id)
    child = Child(
        job=job, idempotency_key=data.idempotency_key, parent_session_key=data.parent_session_key,
        depth=depth, label=(data.label or None) and data.label[:255],
        task_name=(data.task_name or None) and data.task_name[:64], task=data.task[:TASK_MAX],
        model=model, run_timeout_s=timeout, created_at=now,
    )
    db.add(child)
    try:
        db.commit()
    except IntegrityError:
        # Both register() copies posted the same call at once; the other one's row wins
        db.rollback()
        return _admitted(_existing(db, data.idempotency_key))
    return _admitted(child)


def mark_spawned(db: Session, data: ChildSpawned, now: datetime) -> Child | None:
    """Bind the launched session to the oldest unbound child of that parent, same label first."""
    if child := db.scalar(select(Child).where(Child.child_session_key == data.child_session_key)):
        return child  # already bound (hooks fire in both register() copies)
    # shortcut: subagent_spawned carries no toolCallId, so two same-label spawns from one parent in
    # flight at once could bind crosswise, now that the swarm runs maxConcurrent > 1. The swarm skill asks
    # for distinct labels; inject an id to go further (docs/delegation.md, future work 2).
    unbound = list(db.scalars(select(Child).where(
        Child.parent_session_key == data.parent_session_key, Child.status == "admitted",
        Child.child_session_key.is_(None),
    ).order_by(Child.id)))
    child = next((c for c in unbound if c.label == data.label), unbound[0] if unbound else None)
    if child is None:
        return None
    child.child_session_key, child.run_id = data.child_session_key, data.run_id
    child.status, child.started_at = "running", now
    db.commit()
    return child


def mark_ended(db: Session, data: ChildEnded, now: datetime) -> Child | None:
    child = db.scalar(select(Child).where(Child.child_session_key == data.child_session_key))
    # First terminal state wins: a late end after a cancel doesn't reopen the record
    if child is None or child.status not in OPEN_CHILD:
        return child
    child.status, child.ended_at = data.outcome, now
    child.error, child.result = data.error or None, data.result or child.result
    if data.error and child.refusal is None:
        child.refusal = classify(error=data.error)
    if child.retry_of:
        _hand_back(db, child, now)
    db.commit()
    return child


def record_final(db: Session, data: ChildFinal, now: datetime) -> Child | None:
    """Classify a child's final answer; hand a refused benign task to the next worker."""
    child = db.scalar(select(Child).where(Child.child_session_key == data.child_session_key))
    # One classification per child, and none once the job closed it
    if child is None or child.refusal is not None or child.status in ("cancelled", "expired"):
        return child
    child.refusal = classify(text=data.text, task=child.task)
    child.result = data.text[:RESULT_MAX] or None
    if child.refusal != "none":
        child.refused_by = data.model or child.model
        _mutiny(db, child, now)
    db.commit()
    return child


def _lineage(db: Session, child: Child) -> list[Child]:
    """The child, then each child it was reassigned from, back to the original."""
    chain = [child]
    while chain[-1].retry_of is not None:
        chain.append(db.get(Child, chain[-1].retry_of))
    return chain


def _mutiny(db: Session, child: Child, now: datetime) -> None:
    chain = _lineage(db, child)
    why = mutiny_verdict(child, child.job, child.refusal, now, reassigned=len(chain) - 1)
    state = get_state(db)
    env = Env(now, state.gaming, state.cloud_allowed, offload=state.offload)
    tried = [m for c in chain for m in (c.model, plain_model(c.refused_by)) if m]
    model = None if why else next_worker(tried, env)
    if why or model is None:
        child.final = why or "no untried worker left"
        return
    _reassign(db, child, model, now)


def _retry_key(child: Child) -> str:
    # Same agent as the parent; a key of its own so the retry shares no transcript with anyone
    agent = child.parent_session_key.split(":")[1] if child.parent_session_key.startswith("agent:") else "main"
    return f"agent:{agent}:leo-retry:{child.id}"


def _reassign(db: Session, child: Child, model: str, now: datetime) -> None:
    job = child.job
    # A queue item, so the retry waits through a game and skips once the job expires, like any turn.
    # Attempts start one short of the cap: decide() runs it once and a failure fails it, no requeue.
    # The item text is the exact task: a different model is the fix, not a reworded ask.
    item = Item(session_key=_retry_key(child), origin="retry", text=child.task,
                model=model, expires_at=job.expires_at, attempts=MAX_ATTEMPTS - 1, created_at=now)
    db.add(item)
    db.flush()
    left = int((job.expires_at - now).total_seconds())
    db.add(Child(
        job=job, idempotency_key=f"retry:{child.id}", parent_session_key=child.parent_session_key,
        depth=child.depth, label=child.label, task_name=child.task_name, task=child.task,
        model=model, run_timeout_s=min(child.run_timeout_s, left), child_session_key=item.session_key,
        retry_of=child.id, item_id=item.id, created_at=now,
    ))
    child.fallback_model, child.final = model, "reassigned"


def _verdict(retry: Child) -> str:
    if retry.status != "ok":
        return f"retry {retry.status}"
    if retry.refusal not in (None, "none"):
        return retry.final or f"retry refused too ({retry.refusal})"
    return "retry ok"


def _is_terminal(db: Session, retry: Child) -> bool:
    """A retry is terminal when it was not re-prompted (no successor child points at it)."""
    successor = db.scalar(select(Child.id).where(Child.retry_of == retry.id).limit(1))
    return successor is None


def _hand_back(db: Session, retry: Child, now: datetime) -> None:
    """Record how the last reassignment ended on the original, and queue the result to its parent."""
    if not _is_terminal(db, retry):
        return  # reassigned again; the successor hands back when it ends
    chain = _lineage(db, retry)
    original = chain[-1]  # the child the parent is watching
    original.final = _verdict(retry)
    name = original.label or original.task_name or f"child {original.id}"
    body = retry.result if original.final == "retry ok" else (retry.error or retry.result or "")
    text = (
        f"[leo-queue handoff] The delegated task \"{name}\" (job {original.job_id}) was declined by "
        f"{original.refused_by} ({original.refusal}). leo-queue reassigned the same task "
        f"{len(chain) - 1} time(s), last to {retry.model}: {original.final}.\n\n"
        f"{(body or '(no reply text captured)')[:RESULT_MAX]}"
    )
    # Replayed into the parent's session by the drain, the way OpenClaw's announce reports a child
    db.add(Item(session_key=original.parent_session_key, origin="handoff", text=text, created_at=now))


def cancel_job(db: Session, job: Job, reason: str, now: datetime) -> Job:
    if job.status == "open":
        job.status, job.reason = "cancelled", reason
        # shortcut: records the cancel and refuses new spawns; a running child isn't killed, its
        # clamped run timeout bounds it. Kill through OpenClaw's subagent control API to go further.
        for child in job.children:
            if child.status in OPEN_CHILD:
                child.status, child.ended_at, child.error = "cancelled", now, reason
                if child.retry_of:
                    _retry_closed(db, child, "retry cancelled")
        db.commit()
    return job


def get_job(db: Session, job_id: int) -> Job | None:
    return db.get(Job, job_id)


def list_jobs(db: Session, status: str | None, now: datetime) -> list[Job]:
    expire_jobs(db, now)
    db.commit()
    q = select(Job).order_by(Job.id)
    if status:
        q = q.where(Job.status == status)
    return list(db.scalars(q))


def children_by_model(db: Session) -> dict[tuple[str, str], int]:
    rows = db.execute(select(Child.model, Child.status, func.count()).group_by(Child.model, Child.status))
    return {(m or "default", st): n for m, st, n in rows}


def mutinies(db: Session) -> dict[tuple[str, str], int]:
    rows = db.execute(select(Child.refused_by, Child.refusal, func.count())
                      .where(Child.refusal.is_not(None), Child.refusal != "none")
                      .group_by(Child.refused_by, Child.refusal))
    return {(m or "unknown", cat): n for m, cat, n in rows}
