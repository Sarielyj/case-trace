from __future__ import annotations

import hashlib
import json
from pathlib import Path

from teaching_platform.evidence.timeline import (
    build_timeline,
    state_diff,
    teacher_answers,
)


def _png(path: Path, payload: bytes = b"\x89PNG\r\n\x1a\nframe") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def _records(tmp_path: Path) -> list[tuple]:
    digest = _png(tmp_path / "Assets" / "Screenshots" / "before.png")
    return [
        (1, "run-01", "template_loaded", {"template_id": "unity.demo.v1"}),
        (2, "run-01", "initial_state", {"objects": [{"name": "Cube", "position": [0, 0, 0]}]}),
        (3, "run-01-left", "request", {"action": "unity.transform.set", "target_name": "Cube", "parameters": {"position": [1, 0, 0]}}),
        (4, "run-01-left", "result", {"success": True, "event_received": True}),
        (5, "run-01-left", "screenshot_before", {"ref": "Assets/Screenshots/before.png", "exists": True, "sha256": digest, "size": 13}),
        (6, "run-01-left", "state_after", {"objects": [{"name": "Cube", "position": [1, 0, 0]}]}),
        (7, "run-01-left", "changes", {"entries": [{"sequence": 12, "kind": "transformed", "object_name": "Cube"}]}),
        (8, "run-01-left", "reconciliation", {"verdict": "applied", "basis": "receipt+state"}),
        (9, "run-01", "template_report", {"status": "passed"}),
    ]


def test_timeline_groups_by_action_and_keeps_every_recorded_stage(tmp_path: Path) -> None:
    timeline = build_timeline(_records(tmp_path), run_id="run-01", project_root=str(tmp_path))

    assert timeline["counts"]["sections"] == 2
    assert timeline["counts"]["entries"] == len(_records(tmp_path))
    run_section, step = timeline["sections"]
    assert run_section["kind"] == "run"
    assert run_section["title"] == "运行上下文与结论"
    assert step["kind"] == "step"
    assert step["title"] == "unity.transform.set → Cube"
    assert step["evidence_refs"] == [3, 4, 5, 6, 7, 8]
    assert [entry["stage"] for entry in step["entries"]] == [
        "request",
        "result",
        "screenshot_before",
        "state_after",
        "changes",
        "reconciliation",
    ]


def test_timeline_labels_sources_and_links_frames_to_sequences(tmp_path: Path) -> None:
    timeline = build_timeline(_records(tmp_path), run_id="run-01", project_root=str(tmp_path))
    step = timeline["sections"][1]
    by_stage = {entry["stage"]: entry for entry in step["entries"]}

    assert by_stage["screenshot_before"]["source"] == "raw_frame"
    assert by_stage["screenshot_before"]["source_label"] == "原始画面"
    assert by_stage["state_after"]["source"] == "state_readback"
    assert by_stage["reconciliation"]["source"] == "recorded"

    frame = by_stage["screenshot_before"]["frames"][0]
    assert frame["sequence"] == 5
    assert frame["missing"] is False
    assert frame["sha256"] == _png(tmp_path / "Assets" / "Screenshots" / "before.png")


def test_timeline_marks_missing_frame_files_instead_of_dropping_them(tmp_path: Path) -> None:
    records = [
        (1, "run-02", "request", {"action": "unity.scene.save"}),
        (2, "run-02", "screenshot_after", {"ref": "Assets/Screenshots/gone.png"}),
    ]
    timeline = build_timeline(records, run_id="run-02", project_root=str(tmp_path))
    entry = timeline["sections"][0]["entries"][1]

    assert entry["frames"][0]["missing"] is True
    assert entry["frames"][0]["ref"] == "Assets/Screenshots/gone.png"


def test_timeline_reports_missing_stages_rather_than_inventing_them() -> None:
    records = [(1, "run-03-step", "request", {"action": "unity.object.rename"})]
    timeline = build_timeline(records, run_id="run-03")

    section = timeline["sections"][0]
    assert "缺少实际结果记录" in section["missing"]
    assert "缺少状态读回" in section["missing"]
    assert "缺少检查结论" in section["missing"]
    assert len(section["entries"]) == 1


def test_timeline_keeps_intermediate_actions_when_final_state_is_identical(tmp_path: Path) -> None:
    state = {"objects": [{"name": "Cube", "position": [0, 0, 0]}]}
    records = [
        (1, "run-04", "initial_state", state),
        (2, "run-04-move", "request", {"action": "unity.transform.set", "target_name": "Cube"}),
        (3, "run-04-move", "state_after", {"objects": [{"name": "Cube", "position": [2, 0, 0]}]}),
        (4, "run-04-move", "reconciliation", {"verdict": "applied"}),
        (5, "run-04-undo", "request", {"action": "unity.transform.set", "target_name": "Cube"}),
        (6, "run-04-undo", "state_after", state),
        (7, "run-04-undo", "reconciliation", {"verdict": "applied"}),
        (8, "run-04", "template_report", {"status": "passed"}),
    ]
    timeline = build_timeline(records, run_id="run-04", project_root=str(tmp_path))
    diff = state_diff(records[0][3], records[5][3])

    assert diff["identical"] is True
    assert [section["action_id"] for section in timeline["sections"]] == ["run-04", "run-04-move", "run-04-undo"]
    assert timeline["counts"]["entries"] == 8


def test_state_diff_reports_added_removed_and_changed() -> None:
    before = {
        "objects": [
            {"name": "Cube", "position": [0, 0, 0], "components": ["Transform"]},
            {"name": "Old", "position": [5, 0, 0]},
        ]
    }
    after = {
        "objects": [
            {"name": "Cube", "position": [1, 2, 3], "components": ["Transform", "Rigidbody"]},
            {"name": "New", "position": [9, 0, 0]},
        ]
    }
    diff = state_diff(before, after)

    assert diff["added"] == ["New"]
    assert diff["removed"] == ["Old"]
    assert {"name": "Cube", "field": "position", "before": [0, 0, 0], "after": [1, 2, 3]} in diff["changed"]
    assert not diff["identical"]


def test_state_diff_supports_p2_style_state_payloads() -> None:
    before = {"target_name": "P2Target", "position": [0, 0, 0], "others": {"P2Sentinel": [5, 0, 0]}}
    after = {"target_name": "P2Target", "position": [1, 2, 3], "others": {"P2Sentinel": [5, 0, 0]}}
    diff = state_diff(before, after)

    assert diff["changed"] == [{"name": "P2Target", "field": "position", "before": [0, 0, 0], "after": [1, 2, 3]}]
    assert diff["added"] == [] and diff["removed"] == []


def test_timeline_marks_model_claims_as_generated_not_evidence(tmp_path: Path) -> None:
    timeline = build_timeline(
        _records(tmp_path),
        run_id="run-01",
        project_root=str(tmp_path),
        model_claims=["模型声称三步全部完成。"],
    )

    claim = timeline["model_claims"][0]
    assert claim["source"] == "model_generated"
    assert claim["source_label"] == "模型生成说明"
    assert "不凭结果差异补造动作" in timeline["notice"]


def test_teacher_answers_point_back_to_evidence(tmp_path: Path) -> None:
    timeline = build_timeline(_records(tmp_path), run_id="run-01", project_root=str(tmp_path))
    diff = state_diff(_records(tmp_path)[1][3], _records(tmp_path)[5][3])
    answers = teacher_answers(timeline, diff=diff)

    assert answers[0]["answer"] == ["Cube"]
    assert answers[1]["answer"][0]["field"] == "position"
    assert answers[2]["answer"] == "无"


def test_timeline_payload_is_json_serialisable(tmp_path: Path) -> None:
    timeline = build_timeline(_records(tmp_path), run_id="run-01", project_root=str(tmp_path))
    assert json.loads(json.dumps(timeline, ensure_ascii=False))["counts"]["sections"] == 2


def test_frames_resolve_under_any_known_project_root(tmp_path: Path) -> None:
    """多实例（两个工程根）时，画面要按已知根逐个尝试，而不是只认唯一根。"""

    other = tmp_path / "other-project"
    assets = other / "Assets" / "Screenshots"
    digest = _png(assets / "captured.png")
    records = [
        (1, "run-02", "template_loaded", {"template_id": "unity.demo.v1"}),
        (2, "run-02-step", "screenshot_before", {"ref": "Assets/Screenshots/captured.png", "file_name": "captured.png"}),
    ]

    timeline = build_timeline(
        records,
        run_id="run-02",
        project_roots=[str(tmp_path / "unity"), str(other)],
    )

    step = [section for section in timeline["sections"] if section["kind"] == "step"][0]
    frame = step["entries"][0]["frames"][0]
    assert frame["exists"] is True
    assert frame["sha256"] == digest
    assert frame["missing"] is False


def test_teacher_answers_explain_created_objects(tmp_path: Path) -> None:
    """创建型任务没有字段改动，仍要能答"参数怎么变"。"""

    timeline = build_timeline(
        [
            (1, "run-03", "initial_state", {"objects": []}),
            (2, "run-03", "state_after", {"objects": [{"name": "Cube", "position": [0, 0, 0]}]}),
        ],
        run_id="run-03",
    )
    diff = state_diff(timeline["sections"][0]["entries"][0]["payload"], {"objects": [{"name": "Cube", "position": [0, 0, 0]}]})

    answers = teacher_answers(timeline, diff=diff)

    changes = answers[1]["answer"]
    assert changes == [{"name": "Cube", "field": "exists", "before": None, "after": "新增对象"}]
