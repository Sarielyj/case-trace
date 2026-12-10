"""制作流程在省略常规取帧后仍须按 Unity 实际状态决定是否继续。"""

import sys
from pathlib import Path

import pytest

from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.teaching import frame_evidence
from teaching_platform.teaching import step_runner

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from run_unity_recipe import SceneObserver, UnityProjectFileMonitor, _console_delta  # noqa: E402


@pytest.mark.parametrize("wrong_target", [False, True])
def test_monitor_controls_recipe_progress(tmp_path, wrong_target):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    objects = [
        {"name": "Target", "instance_id": 1, "position": [0, 0, 0]},
        {"name": "Other", "instance_id": 2, "position": [0, 0, 0]},
    ]
    calls = []
    frames = []

    class Plugin:
        def call(self, tool, arguments):
            if tool == "teaching_read_scene":
                return {"data": {
                    "objects": [dict(obj) for obj in objects],
                    "active_scene": "Assets/Scene.unity", "is_dirty": False,
                    "project_root": str(tmp_path), "editor_pid": 123, "is_playing": False,
                }}
            if tool == "read_console":
                return {"data": []}
            assert tool == "teaching_collect_changes"
            return {"data": {"epoch": 1, "first_sequence": 0, "last_sequence": 0, "entries": []}}

    def capture(*args):
        frames.append(args)
        return "review.png"

    observer = SceneObserver(
        Plugin(), store, run_id="sample", monitor=True,
        project_root=str(tmp_path), editor_pid=123, capture=capture,
    )

    class Interactor:
        def perform(self, subaction, step, *, calibration):
            observer.begin_step(step)
            observer.begin_subaction(subaction, step)
            calls.append(step["step_id"])
            if step["step_id"] == "move":
                objects[int(wrong_target)]["position"] = [1, 2, 3]
            outcome = {"ok": True}
            observer.end_subaction(subaction, step, outcome)
            return outcome

    steps = [
        {"step_id": "move", "action": "unity.transform.set", "target": "Target",
         "parameters": {"position": [1, 2, 3]}, "visible_subactions": ["input_value"]},
        {"step_id": "save", "action": "unity.scene.save",
         "parameters": {"scene_path": "Assets/Scene.unity"}, "visible_subactions": ["submit"]},
    ]
    report = step_runner.run_recipe(
        store=store, interactor=Interactor(), observer=observer,
        recipe={"steps": steps}, run_id="sample", stop_on_unverified_result=True,
    )
    changes = next(row["payload"] for row in store.list_action("sample-move") if row["stage"] == "step_diff")
    assert changes["started_at_unix_ms"] <= changes["observed_at_unix_ms"]
    assert changes["started_monotonic_ns"] <= changes["observed_monotonic_ns"]
    assert changes["changed"][0]["name"] == ("Other" if wrong_target else "Target")
    assert report["execution_status"] == ("needs_review" if wrong_target else "verified")
    assert calls == (["move"] if wrong_target else ["move", "save"])
    assert len(frames) == int(wrong_target)


def test_new_console_error_is_reported_as_a_step_failure():
    delta = _console_delta(
        [{"type": "warning", "message": "baseline"}],
        [{"type": "warning", "message": "baseline"}, {"type": "error", "message": "new error"}],
    )

    assert [item["message"] for item in delta["errors"]] == ["new error"]
    assert delta["warnings"] == []


def test_project_file_monitor_records_read_only_timestamped_changes(tmp_path):
    monitor = UnityProjectFileMonitor(tmp_path, clock_id="test-clock")
    monitor._previous = monitor._snapshot()
    (tmp_path / "Assets").mkdir()
    (tmp_path / "Assets" / "probe.asset").write_text("probe", encoding="utf-8")

    monitor._poll_once()
    result = monitor.stop()

    assert result["events"][0]["path"] == "Assets/probe.asset"
    assert result["events"][0]["change"] == "created"
    assert result["events"][0]["observed_at_unix_ms"] > 0
    assert result["events"][0]["observed_monotonic_ns"] > 0
    assert result["events"][0]["clock_id"] == "test-clock"


def test_monitored_scene_changes_are_linked_to_gui_events_only_inside_the_step(tmp_path):
    class Plugin:
        def call(self, tool, arguments):
            assert tool == "teaching_collect_changes"
            return {"data": {
                "epoch": 1,
                "first_sequence": 1,
                "last_sequence": 2,
                "entries": [
                    {"sequence": 1, "at_unix_ms": 1002, "source": "object_change_events",
                     "input_channel": "unknown", "action_id": None},
                    {"sequence": 2, "at_unix_ms": 1003, "source": "unrelated_source",
                     "input_channel": "unknown", "action_id": None},
                ],
                "windows": [],
            }}

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    observer = SceneObserver(
        Plugin(), store, run_id="sample", monitor=True,
        project_root=str(tmp_path), editor_pid=123,
    )
    observer._step_id = "create"
    observer._step_started_at_ms = 1000
    observer._window = frame_evidence.FrameWindow(
        store, action_id="sample-create", step_id="create",
    )
    observer._window.record_events(7, [{"kind": "click", "field": "game_object_menu"}])

    changes = observer.collect_changes(0)

    assert changes["entries"][0]["action_id"] == "sample-create"
    assert changes["entries"][0]["input_channel"] == "gui"
    assert changes["entries"][1]["input_channel"] == "unknown"
    assert changes["windows"] == [{
        "action_id": "sample-create",
        "input_channel": "gui",
        "source": "gui_executor",
        "evidence_sequences": [7],
    }]
