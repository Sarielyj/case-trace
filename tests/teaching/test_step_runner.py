from __future__ import annotations

import json

import pytest

from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.teaching import step_runner
from teaching_platform.teaching.step_runner import (
    CalibrationProfile,
    NullInteractor,
    StepRunner,
)

RECIPE = {
    "recipe_id": "unity.gui.test.v1",
    "version": 1,
    "title": "测试配方",
    "steps": [
        {
            "step_id": "create",
            "action": "unity.object.create_primitive",
            "parameters": {"primitive": "cube", "name": "RecipeCube"},
            "visible_subactions": ["open_panel", "input_value", "submit"],
            "visibility": {
                "entry": {"required": True},
                "target": {"required": True},
                "interaction": {"required": True},
                "commit": {"required": True},
                "result": {"required": True},
                "readability": {"required": True},
            },
        }
    ],
}


class FakeInteractor:
    def __init__(self, *, ok: bool = True):
        self.ok = ok
        self.calls: list[str] = []

    def perform(self, subaction, step, *, calibration):
        self.calls.append(subaction)
        if not self.ok:
            return {"ok": False, "error": "WINDOW_NOT_FOUND", "detail": "没找到窗口"}
        return {"ok": True, "detail": subaction}


class FakeObserver:
    def __init__(self, *, changes=None, observations=None, store=None):
        self.changes = list(changes or [])
        self.observations = observations or {}
        self.asked: list[str] = []
        self.evidence_seq = 100
        self.store = store

    def observe(self, step, *, item, action_id=""):
        self.asked.append(item)
        if item in self.observations:
            return self.observations[item]
        if self.store is not None:
            # 观测要落一行真实证据，评估行再引用它——凭空编号不再被接受。
            sequence = self.store.append(
                action_id or "unknown",
                "visibility_proof",
                {"item": item, "detail": f"{item} 已发生"},
            )
            return {"observed": True, "detail": f"{item} 已发生", "evidence": [sequence]}
        self.evidence_seq += 1
        return {"observed": True, "detail": f"{item} 已发生", "evidence": [self.evidence_seq]}

    def read_state(self):
        return {"objects": []}

    def collect_changes(self, after_sequence):
        if self.changes:
            return self.changes.pop(0)
        return {"entries": [], "windows": [], "last_sequence": after_sequence}


def _window(action_id, channel="gui"):
    return {"action_id": action_id, "input_channel": channel}


def _entry(sequence, action_id, channel="gui"):
    return {"sequence": sequence, "action_id": action_id, "input_channel": channel, "source": "action_executor"}


def _store(tmp_path):
    return EvidenceStore(tmp_path / "evidence.sqlite3")


def _run(tmp_path, *, interactor=None, observer=None, channel="gui", calibration=None, recipe=None):
    store = _store(tmp_path)
    if isinstance(observer, FakeObserver):
        observer.store = store
    runner = StepRunner(
        store=store,
        interactor=interactor or FakeInteractor(),
        observer=observer or FakeObserver(),
        recipe=recipe or RECIPE,
        calibration=calibration or CalibrationProfile(),
        channel=channel,
        run_id="run-1",
    )
    return runner.run(), store


def _stages(store, action_id):
    return [row["stage"] for row in store.list_run(action_id)]


def test_gui_run_passes_and_records_two_frames_of_evidence_per_step(tmp_path):
    changes = [
        {"entries": [], "windows": [], "last_sequence": 0},
        {"entries": [_entry(5, "run-1-create")], "windows": [_window("run-1-create")], "last_sequence": 5},
    ]
    observer = FakeObserver(changes=changes)
    report, store = _run(tmp_path, observer=observer)

    assert report["status"] == "passed"
    assert report["demonstration"] is True
    assert report["calibrated"] is False
    step = report["steps"][0]
    assert step["state"] == "passed"
    assert step["visibility"]["interaction"] == "pass"
    assert step["gaps"] == []

    stages = _stages(store, "run-1")
    assert "run_meta" in stages
    assert "runner_report" in stages
    assert stages.count("step_summary") == 1
    assert [s for s in stages if s.startswith("visibility:")] == [
        f"visibility:{item}" for item in ("entry", "target", "interaction", "commit", "result", "readability")
    ]
    assert observer.asked == ["entry", "target", "interaction", "commit", "result", "readability"]


def test_editor_api_channel_can_never_be_a_demonstration(tmp_path):
    changes = [
        {"entries": [], "windows": [], "last_sequence": 0},
        {
            "entries": [_entry(6, "run-1-create", channel="editor_api")],
            "windows": [_window("run-1-create", channel="editor_api")],
            "last_sequence": 6,
        },
    ]
    report, _ = _run(tmp_path, observer=FakeObserver(changes=changes), channel="editor_api")

    assert report["status"] == "failed"
    assert report["demonstration"] is False
    assert "不是界面操作" in report["notice"]
    step = report["steps"][0]
    assert step["visibility"]["interaction"] == "fail"
    assert any(gap.startswith("hidden_channel:editor_api@#6") for gap in step["gaps"])


def test_gui_channel_with_hidden_change_fails_the_step(tmp_path):
    changes = [
        {"entries": [], "windows": [], "last_sequence": 0},
        {"entries": [_entry(7, "run-1-create", channel="script")], "windows": [], "last_sequence": 7},
    ]
    report, _ = _run(tmp_path, observer=FakeObserver(changes=changes))

    assert report["status"] == "failed"
    assert report["demonstration"] is False
    assert "hidden_channel:script@#7" in report["steps"][0]["gaps"]


def test_quiet_gui_window_is_needs_review_not_passed(tmp_path):
    changes = [
        {"entries": [], "windows": [], "last_sequence": 0},
        {"entries": [], "windows": [_window("run-1-create")], "last_sequence": 9},
    ]
    report, _ = _run(tmp_path, observer=FakeObserver(changes=changes))

    step = report["steps"][0]
    assert step["state"] == "needs_review"
    assert step["quiet_window"] is True
    assert any(gap.startswith("quiet_window:") for gap in step["gaps"])
    assert report["demonstration"] is False


def test_missing_observation_is_recorded_as_not_evaluated(tmp_path):
    observer = FakeObserver(observations={"interaction": {}})
    report, store = _run(tmp_path, observer=observer)

    step = report["steps"][0]
    assert step["visibility"]["interaction"] == "not_evaluated"
    assert step["state"] == "failed"
    rows = [
        row
        for row in store.list_run("run-1")
        if row["action_id"] == "run-1-create" and row["stage"] == "visibility:interaction"
    ]
    assert len(rows) == 1
    payload = rows[0]["payload"]
    assert payload["observed"] is None


def test_failed_subaction_stops_the_step_without_claiming_success(tmp_path):
    report, _ = _run(tmp_path, interactor=FakeInteractor(ok=False))

    step = report["steps"][0]
    assert step["state"] == "failed"
    assert any(gap.startswith("open_panel:WINDOW_NOT_FOUND") for gap in step["gaps"])
    assert step["demonstration"] is False


def test_null_interactor_refuses_instead_of_faking(tmp_path):
    report, _ = _run(tmp_path, interactor=NullInteractor())

    step = report["steps"][0]
    assert step["state"] == "failed"
    assert any("UNSUPPORTED_CAPABILITY" in gap for gap in step["gaps"])
    assert report["demonstration"] is False


def test_calibration_profile_marks_whether_it_came_from_a_recording():
    default = CalibrationProfile()
    assert default.calibrated is False
    calibrated = CalibrationProfile(
        menu_open_wait_ms=900,
        inspector_refresh_wait_ms=1100,
        source="human_reference",
        reference="logs/p0-human-reference/U01/xxx.mkv#00:01:20",
    )
    assert calibrated.calibrated is True
    assert calibrated.as_dict()["menu_open_wait_ms"] == 900

    with pytest.raises(ValueError):
        CalibrationProfile(menu_open_wait_ms=0)
    with pytest.raises(ValueError):
        CalibrationProfile(focus_switch_strategy="touch")


def test_run_recipe_helper_returns_the_same_report(tmp_path):
    store = _store(tmp_path)
    report = step_runner.run_recipe(
        store=store,
        interactor=FakeInteractor(),
        observer=FakeObserver(
            store=store,
            changes=[
                {"entries": [], "windows": [], "last_sequence": 0},
                {"entries": [_entry(5, "run-2-create")], "windows": [_window("run-2-create")], "last_sequence": 5},
            ],
        ),
        recipe=RECIPE,
        run_id="run-2",
    )
    assert report["run_id"] == "run-2"
    assert report["status"] == "passed"
