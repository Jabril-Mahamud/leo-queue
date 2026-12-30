from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Origin = Literal["chat", "cron", "heartbeat", "retry", "handoff"]
Difficulty = Literal["easy", "normal", "hard"]


def _naive_utc(v: datetime | None) -> datetime | None:
    # The DB holds naive UTC (see models.utcnow)
    return v.astimezone(UTC).replace(tzinfo=None) if v and v.tzinfo else v


class ItemCreate(BaseModel):
    session_key: str = Field(min_length=1, max_length=255)
    channel: str | None = Field(None, max_length=255)
    origin: Origin = "chat"
    text: str = ""


class ItemPatch(BaseModel):
    difficulty: Difficulty | None = None
    model: str | None = Field(None, max_length=255)
    priority: int | None = Field(None, ge=0, le=9)
    expires_at: datetime | None = None

    _utc = field_validator("expires_at")(_naive_utc)


class Decision(BaseModel):
    id: int
    action: str
    model: str
    reason: str


class ItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    session_key: str
    channel: str | None
    origin: str
    text: str
    difficulty: str | None
    model: str | None
    run_model: str
    priority: int
    not_before: datetime | None
    expires_at: datetime | None
    status: str
    reason: str | None
    attempts: int


class Failure(BaseModel):
    reason: str = ""


class RunEnd(BaseModel):
    ok: bool
    reason: str = Field("", max_length=500)


class StateIn(BaseModel):
    gaming: bool | None = None
    cloud_allowed: bool | None = None
    offload: bool | None = None


class StateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    gaming: bool
    cloud_allowed: bool
    offload: bool
