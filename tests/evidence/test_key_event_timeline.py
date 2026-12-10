"""键盘事件流落到时间线上的展示契约：阶段="键盘输入"，来源是平台自己的事件日志。"""

from __future__ import annotations

from pathlib import Path

from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.evidence.timeline import STAGE_META, build_timeline


def _entries(events: list[dict]) -> list[tuple]:
    return [
        (1, "run-01", "step_request", {"step_id": "rename", "action": "unity.object.rename"}),
        (2, "run-01-rename", "key_event", {"step_id": "rename", "events": events}),
    ]


def test_key_event_stage_is_labelled_as_keyboard_input() -> None:
    # 阶段名与展示标签由 STAGE_META 一处决定，页面拿 entry.kind 决定渲染分支。
    assert STAGE_META["key_event"] == ("input", "键盘输入")

    events = [
        {"t": 0.0, "kind": "click", "field": "name", "region": {"x": 520, "y": 96, "w": 320, "h": 28}},
        {"t": 0.012, "kind": "key", "keys": ["ctrl", "a"], "purpose": "select_all"},
        {"t": 0.03, "kind": "type", "text": "RecipeCube", "field": "name"},
        {"t": 0.048, "kind": "key", "keys": ["enter"], "purpose": "commit"},
    ]
    timeline = build_timeline(_entries(events), run_id="run-01")

    step = next(section for section in timeline["sections"] if section["action_id"] == "run-01-rename")
    entry = next(item for item in step["entries"] if item["stage"] == "key_event")

    assert (entry["kind"], entry["label"]) == ("input", "键盘输入")
    # 事件是平台自己记的，不是录像回放出来的帧证据。
    assert entry["source"] == "recorded"
    assert entry["payload"]["step_id"] == "rename"
    assert [event["kind"] for event in entry["payload"]["events"]] == ["click", "key", "type", "key"]
    assert entry["payload"]["events"][1]["keys"] == ["ctrl", "a"]


def test_store_accepts_key_event_stage(tmp_path: Path) -> None:
    # 阶段名没登记的话 append 会抛 ValueError，脚本跑到这一步就断——先钉住白名单。
    store = EvidenceStore(tmp_path / "evidence.sqlite3")

    sequence = store.append("run-01-rename", "key_event", {"step_id": "rename", "events": []})

    assert sequence >= 1
    stages = [row["stage"] for row in store.list_action("run-01-rename")]
    assert stages == ["key_event"]
