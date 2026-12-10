"""P5 时间线对抗测试：让"看起来通过"的时间线暴露出来。

原则：这些用例不为了变绿而放宽断言；若某条失败，说明实现真的没有做到
计划书 P5 的承诺（"缺失的证据显式标出，而不是静默省略"）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from teaching_platform.core.recovery import build_intent, reconcile_action
from teaching_platform.evidence.store import EvidenceStore, run_root_of
from teaching_platform.evidence.timeline import build_timeline, state_diff, teacher_answers


def _png(path: Path, payload: bytes = b"\x89PNG\r\n\x1a\nframe") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------- ① 孤儿 action_id


def test_orphan_action_without_run_root_must_not_be_listed_as_a_run(tmp_path: Path) -> None:
    """只有步骤记录、没有任何运行级记录的孤儿 action_id，不能被当成一次运行。

    `EvidenceStore.runs()` 用 `run_root_of` 把 `x-step` 归到 `x`；当 `x` 根本不存在时
    `run_root_of` 会返回 action_id 自己，于是孤儿记录会以"运行"的身份出现在列表里，
    前端会显示一次没有任务、没有结论的"运行"。
    """

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        store.append("ghost-run-step", "request", {"action": "unity.transform.set"})
        store.append("ghost-run-step", "result", {"success": True})
        runs = store.runs()
    finally:
        store.close()

    assert runs == [], (
        f"孤儿步骤被当成一次运行列出：{runs}；它没有 template_loaded/template_report，"
        "前端会显示一次没有任务与结论的「运行」"
    )
    listed = {item["run_id"] for item in runs}
    assert "ghost-run-step" not in listed, (
        f"孤儿步骤被当成一次运行列出：{runs}；它没有 template_loaded/template_report，"
        "前端会显示一次没有任务与结论的「运行」"
    )


# ---------------------------------------------------------------- ② 前缀重叠


def test_overlapping_run_ids_follow_longest_prefix(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        store.append("run-1", "template_loaded", {"template_id": "a.v1"})
        store.append("run-1", "template_report", {"status": "passed"})
        store.append("run-1-extra", "template_loaded", {"template_id": "b.v1"})
        store.append("run-1-extra", "template_report", {"status": "failed"})
        store.append("run-1-step", "request", {"action": "unity.object.rename"})
        store.append("run-1-extra-step", "request", {"action": "unity.object.rename"})
        short = store.list_run("run-1")
        long = store.list_run("run-1-extra")
    finally:
        store.close()

    assert {item["action_id"] for item in short} == {"run-1", "run-1-step"}
    assert {item["action_id"] for item in long} == {"run-1-extra", "run-1-extra-step"}
    assert run_root_of("run-1-extra-step", {"run-1", "run-1-extra"}) == "run-1-extra"


# ---------------------------------------------------------------- ③ 画面文件被删除


def test_deleted_frame_file_must_surface_as_missing_evidence(tmp_path: Path) -> None:
    """画面引用存在、文件已被删除：条目要标 missing，且必须进入运行级缺失清单。"""

    missing_ref = "Assets/Screenshots/gone.png"
    records = [
        (1, "run-02", "template_loaded", {"template_id": "unity.demo.v1"}),
        (2, "run-02-left", "request", {"action": "unity.object.create_primitive", "target_name": "Cube"}),
        (3, "run-02-left", "result", {"success": True}),
        (4, "run-02-left", "state_after", {"objects": [{"name": "Cube", "position": [0, 0, 0]}]}),
        (5, "run-02-left", "screenshot_after", {"ref": missing_ref, "exists": True, "sha256": "deadbeef"}),
        (6, "run-02-left", "reconciliation", {"verdict": "applied"}),
        (7, "run-02", "template_report", {"status": "passed"}),
    ]
    timeline = build_timeline(records, run_id="run-02", project_root=str(tmp_path))
    step = next(item for item in timeline["sections"] if item["action_id"] == "run-02-left")
    frame_entry = next(item for item in step["entries"] if item["stage"] == "screenshot_after")

    assert frame_entry["frames"][0]["missing"] is True, "文件不存在时必须标 missing"
    assert any("画面" in item for item in timeline["missing_evidence"]), (
        f"帧文件缺失没有进入 missing_evidence：{timeline['missing_evidence']}"
    )


# ---------------------------------------------------------------- ④ 伪造的 state_after


def test_forged_state_after_contradicting_request_is_not_applied(tmp_path: Path) -> None:
    """request 说移到 (9,9,9)，state_after 却说还在 (0,0,0)：必须判 not_applied，且两者都留在时间线里。"""

    request = {
        "action": "unity.transform.set",
        "action_id": "run-03-move",
        "target_name": "Cube",
        "parameters": {"position": [9.0, 9.0, 9.0]},
    }
    before = {"objects": [{"name": "Cube", "position": [0.0, 0.0, 0.0]}]}
    after = {"is_dirty": False, "objects": [{"name": "Cube", "position": [0.0, 0.0, 0.0]}]}
    intent = build_intent(
        request["action"], target_name=request["target_name"], parameters=request["parameters"],
        action_id=request["action_id"], idempotency_key="",
    )
    result = reconcile_action(
        intent=intent, before_state=before, after_state=after,
        changes=[], receipt={"success": True, "applied": True},
    )
    assert result["verdict"] in {"not_applied", "unknown"}

    records = [
        (1, "run-03", "template_loaded", {"template_id": "unity.demo.v1"}),
        (2, "run-03-move", "request", request),
        (3, "run-03-move", "result", {"success": True, "applied": True}),
        (4, "run-03-move", "state_after", after),
        (5, "run-03-move", "reconciliation", result),
        (6, "run-03", "template_report", {"status": "failed"}),
    ]
    timeline = build_timeline(records, run_id="run-03", project_root=str(tmp_path))
    step = next(item for item in timeline["sections"] if item["action_id"] == "run-03-move")
    stages = [item["stage"] for item in step["entries"]]
    assert "request" in stages and "state_after" in stages
    assert step["evidence_refs"] == [2, 3, 4, 5]


# ---------------------------------------------------------------- ⑤ 无变化时不得编造对象


def test_teacher_answers_do_not_invent_objects_without_changes() -> None:
    records = [
        (1, "run-04", "template_loaded", {"template_id": "unity.demo.v1"}),
        (2, "run-04-save", "request", {"action": "unity.scene.save"}),
        (3, "run-04-save", "result", {"success": True}),
        (4, "run-04-save", "state_after", {"is_dirty": False, "objects": [{"name": "Cube", "position": [0, 0, 0]}]}),
        (5, "run-04", "template_report", {"status": "passed"}),
    ]
    timeline = build_timeline(records, run_id="run-04")
    diff = state_diff({"objects": [{"name": "Cube", "position": [0, 0, 0]}]}, {"objects": [{"name": "Cube", "position": [0, 0, 0]}]})
    assert diff["identical"] is True

    answers = teacher_answers(timeline, diff=diff)
    by_question = {item["question"]: item for item in answers}
    assert by_question["参数具体怎么变？"]["answer"] == []
    assert by_question["这条记录改动了哪个对象？"]["answer"] == []


# ---------------------------------------------------------------- ⑥ 一步两帧只坏一张


def test_one_broken_frame_among_two_must_surface_as_missing_evidence(tmp_path: Path) -> None:
    """同一步有两张画面、只坏其中一张：必须判缺失。

    agent-2 的复验证明：判据写成"全部帧都坏才算坏"（``all``）时，一张坏、一张好，
    运行级的 ``missing_evidence`` 会留空，而 ``no_missing_evidence`` 正是读它——于是
    页面顶部显示"没有缺失证据"，实际已经少了一张画面。判据必须是有任意一帧坏就算缺失。
    """

    good = _png(tmp_path / "unity" / "Assets" / "Screenshots" / "ok.png")
    records = [
        (1, "run-06", "template_loaded", {"template_id": "unity.demo.v1"}),
        (2, "run-06-move", "request", {"action": "unity.transform.set", "target_name": "Cube"}),
        (3, "run-06-move", "screenshot_before", {"ref": "Assets/Screenshots/ok.png", "exists": True, "sha256": good}),
        (4, "run-06-move", "result", {"success": True}),
        (5, "run-06-move", "state_after", {"objects": [{"name": "Cube", "position": [1, 0, 0]}]}),
        (6, "run-06-move", "screenshot_after", {"ref": "Assets/Screenshots/gone.png", "exists": True, "sha256": "deadbeef"}),
        (7, "run-06-move", "reconciliation", {"verdict": "applied"}),
        (8, "run-06", "template_report", {"status": "passed"}),
    ]
    timeline = build_timeline(
        records,
        run_id="run-06",
        project_root=str(tmp_path / "unity"),
    )

    step = next(item for item in timeline["sections"] if item["action_id"] == "run-06-move")
    states = [frame["missing"] for entry in step["entries"] for frame in entry.get("frames") or []]
    assert states == [False, True], f"两张帧的可用状态应是一好一坏，实际 {states}"
    assert any("画面文件不可读取" in item for item in timeline["missing_evidence"]), (
        f"只坏一张画面时没有进入 missing_evidence：{timeline['missing_evidence']}"
    )
    assert any("画面文件不可读取" in item for item in step["missing"]), (
        f"步骤级缺失清单没有标出坏帧：{step['missing']}"
    )
