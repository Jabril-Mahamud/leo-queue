from datetime import UTC, datetime

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.decide import run_model


def utcnow() -> datetime:
    # Naive UTC everywhere: SQLite drops tzinfo, and aware vs naive comparisons raise
    return datetime.now(UTC).replace(tzinfo=None)


class Item(Base):
    __tablename__ = "items"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    session_key: Mapped[str] = mapped_column(String(255), index=True)
    # For cron items this holds the job id: the drain replays them with `openclaw cron run <id>`
    channel: Mapped[str | None] = mapped_column(String(255))
    origin: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text)
    difficulty: Mapped[str | None] = mapped_column(String(16))
    model: Mapped[str | None] = mapped_column(String(255))
    priority: Mapped[int] = mapped_column(default=5)
    not_before: Mapped[datetime | None]
    expires_at: Mapped[datetime | None]
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    reason: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(default=0)

    @property
    def run_model(self) -> str:
        return run_model(self)


class State(Base):
    """One row (id 1)."""

    __tablename__ = "state"

    id: Mapped[int] = mapped_column(primary_key=True)
    gaming: Mapped[bool] = mapped_column(default=False)
    cloud_allowed: Mapped[bool] = mapped_column(default=False)
    offload: Mapped[bool] = mapped_column(default=False)


class Job(Base):
    """One orchestrator session's bounded delegation tree. Holds references, never transcripts."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    orchestrator_session_key: Mapped[str] = mapped_column(String(255), index=True)
    # The queue item that was running in the orchestrator's session when the job opened
    root_item_id: Mapped[int | None] = mapped_column(ForeignKey("items.id"))
    objective: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    expires_at: Mapped[datetime]
    reason: Mapped[str | None] = mapped_column(Text)
    children: Mapped[list["Child"]] = relationship(back_populates="job", order_by="Child.id")


class Child(Base):
    __tablename__ = "children"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    # runId:toolCallId of the parent's sessions_spawn call
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True)
    parent_session_key: Mapped[str] = mapped_column(String(255), index=True)
    depth: Mapped[int]
    label: Mapped[str | None] = mapped_column(String(255))
    task_name: Mapped[str | None] = mapped_column(String(64))
    task: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(255))
    run_timeout_s: Mapped[int]
    child_session_key: Mapped[str | None] = mapped_column(String(255), index=True)
    run_id: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default="admitted", index=True)
    error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]
    # Refusal-aware handoff: the category of the final reply/error, the one retry, and how it ended
    refusal: Mapped[str | None] = mapped_column(String(32))
    refused_by: Mapped[str | None] = mapped_column(String(255))
    fallback_model: Mapped[str | None] = mapped_column(String(255))
    retry_of: Mapped[int | None] = mapped_column(ForeignKey("children.id"))
    # The queue item that runs a retry, so gaming, expiry and attempts apply to it
    item_id: Mapped[int | None] = mapped_column(ForeignKey("items.id"))
    final: Mapped[str | None] = mapped_column(Text)
    job: Mapped[Job] = relationship(back_populates="children")
