import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.crud import item as crud
from app.crud import job as jobs
from app.db import Base, engine, get_db
from app.decide import STATUS
from app.models import Item, utcnow
from app.schemas.item import Decision, Failure, ItemCreate, ItemOut, ItemPatch, RunEnd, StateIn, StateOut
from app.schemas.job import Cancel, ChildCreate, ChildDecision, ChildEnded, ChildFinal, ChildOut, ChildSpawned, JobOut

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

ITEMS = Gauge("leo_queue_items", "Queue items in each status", ["status"])
CHILDREN = Gauge("leo_queue_children", "Delegated children by model and status", ["model", "status"])
MUTINIES = Gauge("leo_queue_mutinies", "Children whose worker refused, by refusing model and category",
                 ["model", "category"])

# Whoever can queue an item gets a turn from an agent with a shell, so there is no open mode:
# without a token the service doesn't start
TOKEN = os.environ["LEO_QUEUE_TOKEN"]
if not TOKEN:
    raise RuntimeError("LEO_QUEUE_TOKEN is empty")


def require_token(authorization: str | None = Header(None)) -> None:
    # Bytes: compare_digest raises on a non-ASCII str, which would be a 500 instead of a 401
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {TOKEN}".encode()):
        raise HTTPException(401, "not authenticated")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # shortcut: create_all, no migrations. Add Alembic before the first column change.
    Base.metadata.create_all(engine)
    # shortcut: create_all doesn't add columns to an existing table. One ALTER per new column
    # until Alembic; IF NOT EXISTS is Postgres-only, and tests build SQLite fresh anyway.
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE state ADD COLUMN IF NOT EXISTS offload boolean NOT NULL DEFAULT false"))
    yield


app = FastAPI(title="leo-queue", lifespan=lifespan)
api = APIRouter(dependencies=[Depends(require_token)])


def _get(db: Session, item_id: int) -> Item:
    item = crud.get_item(db, item_id)
    if item is None:
        raise HTTPException(404, "item not found")
    return item


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/metrics")
def metrics(db: Session = Depends(get_db)):
    counts = crud.counts_by_status(db)
    for status in {*STATUS.values(), "queued", "done"}:
        ITEMS.labels(status).set(counts.get(status, 0))
    # Rebuilt each scrape: a child that left a status must drop that series, not keep its last count
    CHILDREN.clear()
    MUTINIES.clear()
    for (model, status), n in jobs.children_by_model(db).items():
        CHILDREN.labels(model, status).set(n)
    for (model, category), n in jobs.mutinies(db).items():
        MUTINIES.labels(model, category).set(n)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@api.post("/items", response_model=Decision)
def create_item(body: ItemCreate, db: Session = Depends(get_db)):
    now = utcnow()
    item = crud.create_item(db, body, now)
    crud.apply_cuts(db, item.session_key, now)
    action = crud.step(db, item, now)
    db.commit()
    return Decision(id=item.id, action=action, model=item.run_model, reason=item.reason)


@api.get("/items", response_model=list[ItemOut])
def list_items(status: str | None = None, db: Session = Depends(get_db)):
    return crud.list_items(db, status)


@api.patch("/items/{item_id}", response_model=ItemOut)
def patch_item(item_id: int, body: ItemPatch, db: Session = Depends(get_db)):
    return crud.patch_item(db, _get(db, item_id), body)


@api.post("/items/{item_id}/done", response_model=ItemOut)
def done(item_id: int, db: Session = Depends(get_db)):
    return crud.finish(db, _get(db, item_id), ok=True)


@api.post("/items/{item_id}/failed", response_model=ItemOut)
def failed(item_id: int, body: Failure, db: Session = Depends(get_db)):
    return crud.finish(db, _get(db, item_id), ok=False, reason=body.reason)


@api.get("/sessions/{session_key}/running", response_model=ItemOut, responses={204: {"description": "nothing running"}})
def session_running(session_key: str, db: Session = Depends(get_db)):
    items = crud.session_running(db, session_key)
    return items[0] if items else Response(status_code=204)


@api.post("/sessions/{session_key}/end", response_model=ItemOut, responses={204: {"description": "nothing running"}})
def end_session(session_key: str, body: RunEnd, db: Session = Depends(get_db)):
    item = crud.end_session(db, session_key, body.ok, body.reason)
    return item if item else Response(status_code=204)


@api.get("/next", response_model=ItemOut, responses={204: {"description": "nothing to run"}})
def next_item(db: Session = Depends(get_db)):
    item = crud.next_runnable(db, utcnow())
    return item if item else Response(status_code=204)


@api.post("/state", response_model=StateOut)
def set_state(body: StateIn, db: Session = Depends(get_db)):
    return crud.set_state(db, body.model_dump(exclude_none=True))


# Delegation: the parent's sessions_spawn is admitted here (docs/delegation.md)
NONE = {204: {"description": "no matching child"}}


@api.post("/children", response_model=ChildDecision)
def admit_child(body: ChildCreate, db: Session = Depends(get_db)):
    return jobs.admit(db, body, utcnow())


@api.post("/children/spawned", response_model=ChildOut, responses=NONE)
def child_spawned(body: ChildSpawned, db: Session = Depends(get_db)):
    child = jobs.mark_spawned(db, body, utcnow())
    return child if child else Response(status_code=204)


@api.post("/children/ended", response_model=ChildOut, responses=NONE)
def child_ended(body: ChildEnded, db: Session = Depends(get_db)):
    child = jobs.mark_ended(db, body, utcnow())
    return child if child else Response(status_code=204)


@api.post("/children/final", response_model=ChildOut, responses=NONE)
def child_final(body: ChildFinal, db: Session = Depends(get_db)):
    child = jobs.record_final(db, body, utcnow())
    return child if child else Response(status_code=204)


@api.get("/jobs", response_model=list[JobOut])
def list_jobs(status: str | None = None, db: Session = Depends(get_db)):
    return jobs.list_jobs(db, status, utcnow())


def _job(db: Session, job_id: int):
    job = jobs.get_job(db, job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return job


@api.get("/jobs/{job_id}", response_model=JobOut)
def get_job(job_id: int, db: Session = Depends(get_db)):
    jobs.expire_jobs(db, utcnow())
    db.commit()
    return _job(db, job_id)


@api.post("/jobs/{job_id}/cancel", response_model=JobOut)
def cancel_job(job_id: int, body: Cancel, db: Session = Depends(get_db)):
    return jobs.cancel_job(db, _job(db, job_id), body.reason, utcnow())


app.include_router(api)
