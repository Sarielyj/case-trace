from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Observation:
    source: str
    value: Any
    captured_at_ms: int
    received_at_ms: int
    sequence: int


@dataclass(frozen=True)
class ReconciliationResult:
    data_changed: bool
    ui_changed: bool
    intermediate_change_observed: bool
    event_delay_ms: int | None
    gaps: tuple[str, ...]


def reconcile_observations(
    *,
    data: list[Observation],
    ui: list[Observation],
    event_captured_at_ms: int | None = None,
    event_received_at_ms: int | None = None,
    max_event_delay_ms: int = 100,
) -> ReconciliationResult:
    ordered_data = sorted(data, key=lambda item: (item.sequence, item.captured_at_ms))
    ordered_ui = sorted(ui, key=lambda item: (item.sequence, item.captured_at_ms))
    data_changed, data_intermediate = _changes(ordered_data)
    ui_changed, _ = _changes(ordered_ui)
    gaps: list[str] = []
    if data_changed and not ui_changed:
        gaps.append("ui_observation_missing")
    if ui_changed and not data_changed:
        gaps.append("state_confirmation_missing")
    if not ordered_data:
        gaps.append("state_observation_missing")
    delay = None
    if event_captured_at_ms is not None and event_received_at_ms is not None:
        delay = max(0, event_received_at_ms - event_captured_at_ms)
        if delay > max_event_delay_ms:
            gaps.append("event_delayed")
    return ReconciliationResult(
        data_changed=data_changed,
        ui_changed=ui_changed,
        intermediate_change_observed=data_intermediate,
        event_delay_ms=delay,
        gaps=tuple(gaps),
    )


def _changes(observations: list[Observation]) -> tuple[bool, bool]:
    if len(observations) < 2:
        return False, False
    initial = observations[0].value
    final = observations[-1].value
    intermediate = any(item.value != initial for item in observations[1:-1])
    return initial != final, intermediate or any(item.value != initial for item in observations[1:])
