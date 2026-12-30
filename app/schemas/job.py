from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# subagent_ended's outcomes, plus what the service itself ends a child with
Outcome = Literal["ok", "error", "timeout", "killed", "reset", "deleted"]


class ChildCreate(BaseModel):
    """The parent's sessions_spawn call, as the plugin sees it in before_tool_call."""

    parent_session_key: str = Field(min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=255)
    # Truncated, not rejected: refusing an over-long brief would only make Leo retry it
    task: str = ""
    label: str | None = None
    task_name: str | None = None
    model: str | None = Field(None, max_length=255)
    run_timeout_s: int | None = Field(None, ge=0)


class ChildDecision(BaseModel):
    action: Literal["admit", "refuse"]
    reason: str
    job_id: int | None = None
    child_id: int | None = None
    run_timeout_s: int = 0
    model: str | None = None


class ChildSpawned(BaseModel):
    parent_session_key: str = Field(min_length=1, max_length=255)
    child_session_key: str = Field(min_length=1, max_length=255)
    label: str | None = None
    run_id: str | None = Field(None, max_length=255)


class ChildEnded(BaseModel):
    child_session_key: str = Field(min_length=1, max_length=255)
    outcome: Outcome = "ok"
    error: str = Field("", max_length=500)
    result: str = Field("", max_length=2000)


class ChildOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: int
    created_at: datetime
    parent_session_key: str
    depth: int
    label: str | None
    task_name: str | None
    task: str
    model: str | None
    run_timeout_s: int
    child_session_key: str | None
    run_id: str | None
    status: str
    error: str | None
    result: str | None
    started_at: datetime | None
    ended_at: datetime | None
    refusal: str | None
    refused_by: str | None
    fallback_model: str | None
    retry_of: int | None
    item_id: int | None
    final: str | None


class ChildFinal(BaseModel):
    """A child's natural final answer, from before_agent_finalize."""

    child_session_key: str = Field(min_length=1, max_length=255)
    model: str | None = Field(None, max_length=255)
    text: str = ""


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    orchestrator_session_key: str
    root_item_id: int | None
    objective: str | None
    status: str
    expires_at: datetime
    reason: str | None
    children: list[ChildOut]


class Cancel(BaseModel):
    reason: str = Field("cancelled", max_length=500)
