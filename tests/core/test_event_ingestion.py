from __future__ import annotations

from teaching_platform.adapters.fake import FakeAdapter
from teaching_platform.core.events import EventBatch
from teaching_platform.core.service import FrameworkService
from teaching_platform.core.store import FrameworkStore


def event_batch(sequence: int, *, received_at_ms: int | None = None, value: int | None = None) -> EventBatch:
    return EventBatch(
        stream_id="stream_editor_001",
        source_id="adapter_unity_001",
        source_sequence=sequence,
        generation=1,
        received_at_ms=received_at_ms if received_at_ms is not None else sequence * 120,
        captured_at_ms=sequence * 100,
        correlation_id=None,
        payload_schema="state.v1",
        event_type="state_changed",
        event_kind="state",
        payload={"value": value if value is not None else sequence},
    )


def create_task(service, sample_payload) -> str:
    response = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    return response["task_id"]


def test_c07_duplicate_source_event_is_deduplicated(service, sample_payload):
    task_id = create_task(service, sample_payload)
    first = service.ingest_source_event(task_id, event_batch(1, received_at_ms=120))
    count_after_first = len(service.store.read_events(task_id))
    duplicate = service.ingest_source_event(task_id, event_batch(1, received_at_ms=180))

    assert duplicate.duplicate is True
    assert duplicate.event_sequence == first.event_sequence
    assert len(service.store.read_events(task_id)) == count_after_first


def test_c07_reused_source_sequence_with_changed_content_is_rejected(service, sample_payload):
    task_id = create_task(service, sample_payload)
    service.ingest_source_event(task_id, event_batch(1))

    try:
        service.ingest_source_event(task_id, event_batch(1, value=99))
    except ValueError as exc:
        assert "不同事件内容" in str(exc)
    else:
        raise AssertionError("同一来源序号不能覆盖已接收事件。")


def test_c07_source_sequence_gap_is_reported_and_clears_when_delayed_event_arrives(service, sample_payload):
    task_id = create_task(service, sample_payload)
    service.ingest_source_event(task_id, event_batch(1))
    third = service.ingest_source_event(task_id, event_batch(3, received_at_ms=500))

    assert third.gap is True
    assert third.missing_ranges == ((2, 2),)
    query = sample_payload("valid.request.get_evidence")
    query.update(task_id=task_id, cursor=None)
    assert service.call_tool("get_evidence", query)["data"]["gap"] is True

    delayed = service.ingest_source_event(task_id, event_batch(2, received_at_ms=450))

    assert delayed.gap is False
    assert service.store.source_event_gaps(task_id) == []


def test_c07_evidence_cursor_rejects_future_sequence_and_pages_with_more_flag(service, sample_payload):
    task_id = create_task(service, sample_payload)
    service.ingest_source_event(task_id, event_batch(1))
    service.ingest_source_event(task_id, event_batch(2))
    query = sample_payload("valid.request.get_evidence")
    query.update(task_id=task_id, cursor=None, limit=1)

    first = service.call_tool("get_evidence", query)
    assert first["data"]["has_more"] is True

    invalid = dict(query, cursor=f"{task_id}:999999")
    response = service.call_tool("get_evidence", invalid)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "INVALID_ARGUMENT"


def test_c07_source_capture_time_and_delayed_receive_time_are_both_preserved(service, sample_payload):
    task_id = create_task(service, sample_payload)
    service.ingest_source_event(task_id, event_batch(1, received_at_ms=750))

    row = next(row for row in service.store.read_events(task_id) if row["event_type"] == "source_event")
    query = sample_payload("valid.request.get_evidence")
    query.update(task_id=task_id, cursor=None)
    items = service.call_tool("get_evidence", query)["data"]["items"]
    observation = next(item for item in items if item["source_id"] == "adapter_unity_001")

    assert row["payload"]["captured_at_ms"] == 100
    assert row["payload"]["received_at_ms"] == 750
    assert observation["captured_at_ms"] == 100
    assert observation["received_at_ms"] == 750
    assert observation["payload_schema"] == "state.v1"
    assert observation["payload"] == {"value": 1}


def test_c07_expired_cursor_returns_persisted_recovery_cursor_after_restart(
    registry, project_root, sample_payload, tmp_path
):
    database = tmp_path / "cursor-retention.sqlite3"
    first = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    task_id = create_task(first, sample_payload)
    first.ingest_source_event(task_id, event_batch(1))
    first.ingest_source_event(task_id, event_batch(2))
    query = sample_payload("valid.request.get_evidence")
    query.update(task_id=task_id, cursor=f"{task_id}:1", limit=1)
    first.store.set_event_recovery_floor(task_id, 3)

    expired = first.call_tool("get_evidence", query)
    assert expired["outcome"] == "error"
    assert expired["error"]["code"] == "CURSOR_EXPIRED"
    assert expired["error"]["retry_policy"] == "read_retry"
    detail = expired["error"]["details"][0]
    assert detail["field"] == "cursor"
    assert f"{task_id}:2" in detail["message"]
    first.close()

    reopened = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    try:
        after_restart = reopened.call_tool("get_evidence", query)
        assert after_restart["error"] == expired["error"]
        resumed = sample_payload("valid.request.get_evidence")
        resumed.update(task_id=task_id, cursor=f"{task_id}:2", limit=1)
        page = reopened.call_tool("get_evidence", resumed)
        assert page["outcome"] == "ok"
        assert [item["source_sequence"] for item in page["data"]["items"]] == [2]
    finally:
        reopened.close()
