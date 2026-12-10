from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field, StrictInt, StrictStr

from .models import StrictModel
from .store import FrameworkStore


class EventBatch(StrictModel):
    stream_id: StrictStr
    source_id: StrictStr
    source_sequence: StrictInt = Field(gt=0)
    generation: StrictInt = Field(gt=0)
    received_at_ms: StrictInt = Field(ge=0)
    captured_at_ms: StrictInt = Field(ge=0)
    correlation_id: StrictStr | None
    payload_schema: StrictStr
    event_type: StrictStr
    event_kind: Literal["action", "state", "ui", "gap", "verification"]
    payload: dict[str, Any]


@dataclass(frozen=True)
class EventIngestResult:
    event_sequence: int
    duplicate: bool
    missing_ranges: tuple[tuple[int, int], ...]

    @property
    def gap(self) -> bool:
        return bool(self.missing_ranges)


class EventIngestor:
    def __init__(self, store: FrameworkStore) -> None:
        self.store = store

    def ingest(self, task_id: str, batch: EventBatch) -> EventIngestResult:
        if self.store.get_task(task_id) is None:
            raise ValueError("事件所属任务不存在。")
        sequence, duplicate = self.store.append_source_event(task_id, batch.model_dump(mode="json"))
        gaps = self.store.source_event_gaps(task_id)
        ranges = next(
            (
                tuple(tuple(item) for item in gap["missing_ranges"])
                for gap in gaps
                if gap["stream_id"] == batch.stream_id
                and gap["source_id"] == batch.source_id
                and gap["generation"] == batch.generation
            ),
            (),
        )
        return EventIngestResult(sequence, duplicate, ranges)
