import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.recording.ffmpeg_recorder import CaptureTarget
from teaching_platform.teaching import step_runner as sr


class Recorder:
    def __init__(self):
        self.failed = False
        self.aborts = []
        self.started = threading.Event()

    def start(self, path, target, *, clock_id, **opts):
        self.recording_id = "rec"
        self.origin = time.monotonic_ns() - 10_000_000
        self.clock_id = clock_id
        self.path = Path(path)
        self.started.set()
        return self

    def status(self):
        if self.failed:
            raise PlatformError("MEDIA_CAPTURE_FAILED", "模拟中途退出")
        return {"state": "recording"}

    def abort(self, reason):
        self.aborts.append(reason)

    def stop(self):
        self.path.write_bytes(b"verified")
        return SimpleNamespace(media_valid=True, path=self.path, recording_id="rec", anchor={"first_frame_low_ns": self.origin, "first_frame_high_ns": self.origin, "clock_id": self.clock_id}, frame_pts_ms=tuple(range(0, 3000, 10)), stop_dispatch_ms=1, finalize_ms=2)


def test_mid_capture_exit_blocks_next_real_runner_subaction(tmp_path):
    from teaching_platform.recording.coordinator import RecordingConfig
    recorder = Recorder()
    store = EvidenceStore(tmp_path / "e.sqlite3")
    calls = []
    class Interactor:
        def perform(self, subaction, step, **kwargs):
            calls.append(subaction)
            recorder.failed = True
            return {"ok": True}
    observer = SimpleNamespace(collect_changes=lambda _: {})
    recipe = {"recipe_id": "test", "steps": [{"step_id": "s", "action": "unity.object.create", "visible_subactions": ["click_menu", "submit"]}]}
    with pytest.raises(PlatformError):
        sr.run_recipe(store=store, interactor=Interactor(), observer=observer, recipe=recipe, run_id="run", recording=RecordingConfig(tmp_path / "out.mkv", CaptureTarget(), recorder=recorder))
    assert calls == ["click_menu"]
    assert recorder.aborts
    assert any(row["stage"] == "recording_failure" for row in store.list_run("run"))


def test_original_recipe_exception_survives_cleanup_failure(tmp_path, monkeypatch):
    from teaching_platform.recording.coordinator import RecordingConfig
    recorder = Recorder()
    original = RuntimeError("配方原始异常")
    def fail(self):
        raise original
    def cleanup(reason):
        raise OSError("清理错误")
    recorder.abort = cleanup
    monkeypatch.setattr(sr.StepRunner, "run", fail)
    with pytest.raises(RuntimeError) as exc:
        sr.run_recipe(store=EvidenceStore(tmp_path / "e.db"), interactor=None, observer=None, recipe={}, recording=RecordingConfig(tmp_path / "out.mkv", CaptureTarget(), recorder=recorder))
    assert exc.value is original


@pytest.mark.parametrize("status,expected", [("failed", "failed"), ("passed", "needs_review")])
def test_media_success_does_not_bypass_recipe_or_visual_gate(tmp_path, monkeypatch, status, expected):
    from teaching_platform.recording.coordinator import RecordingConfig
    def run(self):
        now = time.monotonic_ns()
        self.store.append(self.run_id + "-s", "subaction_timing", {"started_monotonic_ns": now, "finished_monotonic_ns": now, "clock_id": self.store.clock_id})
        return {"status": status, "run_id": self.run_id}
    monkeypatch.setattr(sr.StepRunner, "run", run)
    report = sr.run_recipe(store=EvidenceStore(tmp_path / "e.db"), interactor=None, observer=None, recipe={}, run_id="run", recording=RecordingConfig(tmp_path / "out.mkv", CaptureTarget(), recorder=Recorder()))
    assert report["status"] == status
    assert report["recording"]["media_valid"] is True
    assert report["teaching_status"] == expected
    assert report["teaching_publishable"] is False
    assert (tmp_path / "out.mkv.alignment.json").is_file()


def test_watchdog_reacts_while_gui_call_is_blocked(tmp_path, monkeypatch):
    from teaching_platform.recording.coordinator import RecordingConfig
    recorder = Recorder()
    def run(self):
        recorder.failed = True
        deadline = time.monotonic() + 1
        while not recorder.aborts and time.monotonic() < deadline:
            time.sleep(.01)
        assert recorder.aborts, "监视器应在同步 GUI 调用阻塞期间清理录制进程"
        self.recording_guard()
    monkeypatch.setattr(sr.StepRunner, "run", run)
    with pytest.raises(PlatformError):
        sr.run_recipe(store=EvidenceStore(tmp_path / "e.db"), interactor=None, observer=None, recipe={}, recording=RecordingConfig(tmp_path / "out.mkv", CaptureTarget(), recorder=recorder))
