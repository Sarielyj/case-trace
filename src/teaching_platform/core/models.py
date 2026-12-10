from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class RequestHeader(StrictModel):
    contract_version: Literal["0.2"]
    request_id: StrictStr


class ResponseEnvelope(StrictModel):
    contract_version: Literal["0.2"]
    request_id: StrictStr
    task_id: StrictStr | None
    control_revision: StrictInt | None
    outcome: Literal["ok", "accepted", "error"]
    data: dict[str, Any] | None
    error: dict[str, Any] | None


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    STOP_REQUESTED = "stop_requested"
    PAUSED = "paused"
    NEEDS_AGENT = "needs_agent"
    RECONCILING = "reconciling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttemptState(StrEnum):
    PREPARED = "prepared"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"
