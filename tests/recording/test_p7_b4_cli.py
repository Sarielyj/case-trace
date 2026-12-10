import asyncio
import subprocess
import sys
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "artifacts" / "p7-matrix-v3" / "run_b2_trial.py"


def load_runner():
    spec = importlib.util.spec_from_file_location("p7_matrix_runner", RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_p7_runner_exposes_recorder_exit_fault_mode():
    result = subprocess.run(
        [sys.executable, str(RUNNER), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "--b4-fault" in result.stdout
    assert "--recorder-exit-offset-seconds" in result.stdout


def test_p7_runner_exposes_b4_normal_stop_mode():
    result = subprocess.run(
        [sys.executable, str(RUNNER), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "normal-stop" in result.stdout


def test_p7_runner_exposes_b4_layout_change_mode():
    result = subprocess.run(
        [sys.executable, str(RUNNER), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "layout-change" in result.stdout
    assert "--layout-change-offset-seconds" in result.stdout
    assert "--layout-change-duration-ms" in result.stdout


def test_layout_change_schedule_fits_between_recipe_windows():
    runner = load_runner()

    result = runner.validate_layout_change_schedule((5, 60, 115, 170), 180, 50, 4000)

    assert result == {"previous_cycle_offset_s": 5, "next_cycle_offset_s": 60}
    with pytest.raises(ValueError, match="recipe windows"):
        runner.validate_layout_change_schedule((5, 60, 115, 170), 180, 45, 4000)
    with pytest.raises(ValueError, match="recipe windows"):
        runner.validate_layout_change_schedule((5, 60, 115, 170), 180, 57, 4000)


def test_layout_change_helper_declares_window_restore_api():
    helper = ROOT / "scripts" / "p7_inject_layout_change.ps1"
    source = helper.read_text(encoding="utf-8")

    assert "public static extern bool ShowWindow" in source
    assert "$coordinateTolerancePx = 2" in source
    assert "[Math]::Abs($report.restored.normal_rect.right - $baseline.normal_rect.right) -le $coordinateTolerancePx" in source


def test_p6_runner_supports_parent_verified_project_root():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_unity_recipe.py"), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "--project-root-preverified" in result.stdout


def test_obs_binary_fingerprint_captures_version_path_and_sha256():
    runner = load_runner()
    completed = SimpleNamespace(
        returncode=0,
        stdout='{"pid":44304,"process_name":"obs64.exe","executable":"E:\\\\OBS\\\\obs64.exe","file_version":"33.0.1","product_version":"33.0.1","sha256":"ABC123"}',
        stderr="",
    )

    with patch.object(runner.subprocess, "run", return_value=completed), patch.object(runner, "sha256", return_value="ABC123"):
        result = runner.process_binary_fingerprint(44304)

    assert result["file_version"] == "33.0.1"
    assert result["executable"].endswith("obs64.exe")
    assert result["sha256"] == "ABC123"


def test_recording_media_integrity_reports_corrupt_video(tmp_path):
    runner = load_runner()
    recording = tmp_path / "recording-partial.mp4"
    recording.write_bytes(b"partial media")
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.write_bytes(b"test binary")
    media_info = SimpleNamespace(
        duration_s=16.704,
        video_codec="h264",
        audio_codec="aac",
    )
    video_decode = SimpleNamespace(returncode=3199971767, stderr="corrupt input packet in stream 0", stdout="")
    audio_decode = SimpleNamespace(returncode=0, stderr="", stdout="")

    with patch.object(runner, "find_ffmpeg", return_value=(ffmpeg, "path")), \
         patch.object(runner, "probe_media", return_value=media_info), \
         patch.object(runner.subprocess, "run", side_effect=[video_decode, audio_decode]) as run, \
         patch.object(runner, "sha256", return_value="ABC123"):
        result = runner.verify_recording_media(recording)

    assert result["status"] == "failed"
    assert result["video_decode_exit_code"] == -1094995529
    assert result["audio_decode_exit_code"] == 0
    assert "corrupt input packet" in result["decode_error"]
    command = run.call_args_list[0].args[0]
    assert command[command.index("-fps_mode") + 1] == "passthrough"
    assert command[command.index("-enc_time_base") + 1] == "demux"


def test_recording_media_integrity_checks_audio_and_video_separately(tmp_path):
    runner = load_runner()
    recording = tmp_path / "recording-partial.mp4"
    recording.write_bytes(b"partial media")
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.write_bytes(b"test binary")
    media_info = SimpleNamespace(
        duration_s=16.704,
        video_codec="h264",
        audio_codec="aac",
    )
    video_decode = SimpleNamespace(returncode=1, stderr="corrupt input packet", stdout="")
    audio_decode = SimpleNamespace(returncode=0, stderr="", stdout="")

    with patch.object(runner, "find_ffmpeg", return_value=(ffmpeg, "path")), \
         patch.object(runner, "probe_media", return_value=media_info), \
         patch.object(runner.subprocess, "run", side_effect=[video_decode, audio_decode]) as run, \
         patch.object(runner, "sha256", return_value="ABC123"):
        result = runner.verify_recording_media(recording)

    assert len(run.call_args_list) == 2
    assert result["status"] == "failed"
    assert result["video_decode_exit_code"] == 1
    assert result["audio_decode_exit_code"] == 0
    assert run.call_args_list[0].args[0][run.call_args_list[0].args[0].index("-map") + 1] == "0:v:0"
    assert run.call_args_list[1].args[0][run.call_args_list[1].args[0].index("-map") + 1] == "0:a:0"


def test_recording_media_integrity_requires_audio_stream(tmp_path):
    runner = load_runner()
    recording = tmp_path / "recording.mp4"
    recording.write_bytes(b"video without audio")
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.write_bytes(b"test binary")
    media_info = SimpleNamespace(duration_s=16.0, video_codec="h264", audio_codec=None)
    video_decode = SimpleNamespace(returncode=0, stderr="", stdout="")

    with patch.object(runner, "find_ffmpeg", return_value=(ffmpeg, "path")), \
         patch.object(runner, "probe_media", return_value=media_info), \
         patch.object(runner.subprocess, "run", return_value=video_decode), \
         patch.object(runner, "sha256", return_value="ABC123"):
        result = runner.verify_recording_media(recording)

    assert result["status"] == "failed"
    assert result["audio_decode_status"] == "missing"


def test_recording_media_integrity_reports_file_io_failure(tmp_path):
    runner = load_runner()

    result = runner.verify_recording_media(tmp_path / "missing.mp4")

    assert result["status"] == "unavailable"
    assert "FileNotFoundError" in result["error"]


def test_recording_media_integrity_result_is_written_to_manifest(tmp_path):
    runner = load_runner()
    recording = tmp_path / "recording-partial.mp4"
    integrity = {"status": "failed", "video_decode_status": "failed"}
    manifest = {}

    with patch.object(runner, "verify_recording_media", return_value=integrity):
        passed = runner.record_media_integrity(manifest, recording)

    assert passed is False
    assert manifest["media_integrity"] == integrity


def test_archived_media_path_is_written_before_integrity_check(tmp_path):
    runner = load_runner()
    recording = tmp_path / "recording-partial.mp4"
    recording.write_bytes(b"partial media")
    manifest = {}

    def verify_after_path_write(target_manifest, path):
        assert target_manifest["recording_path"] == str(path)
        return False

    with patch.object(runner, "record_media_integrity", side_effect=verify_after_path_write):
        passed = runner.record_archived_media(manifest, recording)

    assert passed is False
    assert manifest["recording_size_bytes"] == len(b"partial media")
    assert manifest["recording_sha256"] == runner.sha256(recording)


def test_p7_runner_exit_code_requires_all_cycles_to_complete():
    runner = load_runner()

    assert runner.exit_code_for_status("completed_all_cycles") == 0
    assert runner.exit_code_for_status("failed_or_incomplete_cycles") != 0


def test_p6_exception_summary_uses_last_nonempty_stderr_line():
    runner = load_runner()

    assert runner.p6_exception_summary("Traceback (most recent call last):\nRuntimeError: recorder exited\n") == "RuntimeError: recorder exited"


def test_runner_exception_traceback_preserves_the_originating_frame():
    runner = load_runner()

    try:
        raise IndexError("list index out of range")
    except IndexError as error:
        details = runner.exception_traceback(error)

    assert "IndexError: list index out of range" in details
    assert "raise IndexError" in details


def test_sync_plugin_call_has_a_total_wall_clock_deadline():
    runner = load_runner()
    plugin = runner.SyncPlugin("http://127.0.0.1:8080/mcp", timeout=0.01)

    async def blocked_call(tool, arguments):
        await asyncio.sleep(1)

    with patch.object(plugin, "_call", blocked_call), pytest.raises(TimeoutError, match="read_console"):
        plugin.call("read_console", {})


def test_project_root_verification_has_a_total_wall_clock_deadline():
    runner = load_runner()
    plugin = runner.SyncPlugin("http://127.0.0.1:8080/mcp", timeout=0.01, unity_instance="p7")

    async def blocked_verification(expected):
        await asyncio.sleep(1)

    with patch.object(plugin, "_verify_project_root", blocked_verification), pytest.raises(TimeoutError, match="project/info"):
        plugin.verify_project_root("D:/p7")


def test_seed_reset_saves_dirty_scene_before_external_restore():
    runner = load_runner()

    class FakePlugin:
        def __init__(self):
            self.actions = []

        def call(self, tool, args):
            self.actions.append((tool, args["action"]))
            if args["action"] == "get_active":
                return {"success": True, "data": {"isDirty": True}}
            return {"success": True}

    plugin = FakePlugin()
    result = runner.save_dirty_scene_before_reset(plugin)

    assert result["saved"] is True
    assert plugin.actions == [("manage_scene", "get_active"), ("manage_scene", "save")]


def test_focus_helper_failure_surfaces_stderr_instead_of_index_error():
    runner = load_runner()
    failed_process = SimpleNamespace(returncode=1, stdout="", stderr="focus helper failed")

    with patch.object(runner.subprocess, "run", return_value=failed_process):
        with pytest.raises(RuntimeError, match="focus helper failed"):
            runner.focus_unity(12345)


@pytest.mark.parametrize(
    ("operation", "call"),
    [
        ("OBS stop", lambda runner: runner.control_recording("stop", 45660, 33888)),
        ("种子场景外部改动对话框处理", lambda runner: runner.confirm_seed_reload_dialog(45660)),
    ],
)
def test_successful_helper_with_empty_stdout_reports_diagnostic(operation, call):
    runner = load_runner()
    completed = SimpleNamespace(returncode=0, stdout="", stderr="helper returned no JSON")

    with patch.object(runner.subprocess, "run", return_value=completed):
        with pytest.raises(RuntimeError, match=operation) as error:
            call(runner)

    assert "helper returned no JSON" in str(error.value)


def test_obs_log_snapshot_copies_the_latest_obs_log(tmp_path, monkeypatch):
    runner = load_runner()
    obs_logs = tmp_path / "obs-studio" / "logs"
    obs_logs.mkdir(parents=True)
    older = obs_logs / "2026-11-21 10-00-00.txt"
    latest = obs_logs / "2026-11-22 10-00-00.txt"
    older.write_text("old log", encoding="utf-8")
    latest.write_text("recording stopped unexpectedly", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    output = tmp_path / "trial"
    output.mkdir()

    snapshot = runner.capture_obs_log_snapshot(output, "before")

    copied = output / "obs-log-before.txt"
    assert copied.read_text(encoding="utf-8") == "recording stopped unexpectedly"
    assert snapshot["status"] == "captured"
    assert snapshot["sha256"] == runner.sha256(copied)


def test_seed_restore_does_not_rewrite_an_already_matching_file(tmp_path):
    runner = load_runner()
    seed = tmp_path / "SampleScene.unity"
    source = tmp_path / "seed-SampleScene.unity"
    seed.write_text("canonical seed", encoding="utf-8")
    source.write_text("canonical seed", encoding="utf-8")
    original_mtime = seed.stat().st_mtime_ns

    copied = runner.restore_seed_file(seed, source, runner.sha256(source))

    assert copied is False
    assert seed.stat().st_mtime_ns == original_mtime


def test_wait_for_unity_ready_retries_missing_instance():
    runner = load_runner()

    class FakePlugin:
        def __init__(self):
            self.calls = 0

        def call(self, tool, args):
            self.calls += 1
            if self.calls == 1:
                return {"text": "Instance not found after Unity domain reload"}
            return {"success": True, "data": {"isDirty": False}}

    plugin = FakePlugin()
    with patch.object(runner.time, "sleep"):
        result = runner.wait_for_unity_ready(plugin, timeout_seconds=2)

    assert result["success"] is True
    assert plugin.calls == 2


def test_wait_for_unity_ready_refocuses_p7_after_missing_ping():
    runner = load_runner()

    class FakePlugin:
        def __init__(self):
            self.calls = 0

        def call(self, tool, args):
            self.calls += 1
            if self.calls == 1:
                return {"error": "Unity session not ready (ping not answered)"}
            return {"success": True, "data": {"isDirty": False}}

    plugin = FakePlugin()
    with patch.object(runner, "is_p7_foreground", return_value=False), patch.object(runner, "focus_unity") as focus, patch.object(runner.time, "sleep"):
        result = runner.wait_for_unity_ready(plugin, timeout_seconds=2, unity_pid=45660)

    assert result["success"] is True
    focus.assert_called_once_with(45660)


def test_active_scene_is_seed_requires_clean_canonical_scene():
    runner = load_runner()

    assert runner.active_scene_is_seed({
        "success": True,
        "data": {
            "path": "Assets/Scenes/SampleScene.unity",
            "isDirty": False,
            "isLoaded": True,
            "rootCount": 5,
        },
    }) is True
    assert runner.active_scene_is_seed({
        "success": True,
        "data": {
            "path": "Assets/Scenes/SampleScene.unity",
            "isDirty": False,
            "isLoaded": True,
            "rootCount": 6,
        },
    }) is False


def test_reload_dialog_helper_passes_stability_window():
    runner = load_runner()
    completed = SimpleNamespace(returncode=0, stdout='{"status":"no_prompt"}\n', stderr="")

    with patch.object(runner.subprocess, "run", return_value=completed) as run:
        result = runner.confirm_seed_reload_dialog(45660, timeout_seconds=5, stable_seconds=2)

    assert result["status"] == "no_prompt"
    assert "-StableSeconds" in run.call_args.args[0]
    assert "2" in run.call_args.args[0]


def test_dispatch_window_tolerance_is_strictly_two_seconds():
    runner = load_runner()
    target = 50_000_000_000

    assert runner.dispatch_window_missed(target + 2_000_000_000, target) is False
    assert runner.dispatch_window_missed(target + 2_000_000_001, target) is True


def test_focus_gate_skips_process_launch_when_p7_is_already_foreground():
    runner = load_runner()
    with patch.object(runner, "is_p7_foreground", return_value=True), patch.object(runner, "focus_unity") as focus:
        result = runner.ensure_p7_foreground(45660)

    assert result == {"foreground_pid": 45660, "already_foreground": True}
    focus.assert_not_called()
def test_b4_cli_exposes_lock_screen_fault():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    runner = root / "artifacts" / "p7-matrix-v3" / "run_b2_trial.py"
    result = subprocess.run([sys.executable, str(runner), "--help"], capture_output=True, text=True, check=False)

    assert result.returncode == 0
    assert "lock-screen" in result.stdout
    assert "--lock-screen-offset-seconds" in result.stdout


def test_lock_screen_monitor_stays_alive_until_manual_unlock(tmp_path):
    runner = load_runner()
    events = tmp_path / "lock-screen-events.jsonl"
    events.write_text('{"event":"session_locked"}\n', encoding="utf-8")

    assert runner.lock_screen_unlock_pending(events)

    with events.open("a", encoding="utf-8") as stream:
        stream.write('{"event":"session_unlocked"}\n')
    assert not runner.lock_screen_unlock_pending(events)


def test_lock_screen_state_is_active_only_after_last_lock_event(tmp_path):
    runner = load_runner()
    events = tmp_path / "lock-screen-events.jsonl"
    events.write_text('{"event":"session_locked"}\n', encoding="utf-8")

    assert runner.lock_screen_session_active(events)

    with events.open("a", encoding="utf-8") as stream:
        stream.write('{"event":"session_unlocked"}\n')
    assert not runner.lock_screen_session_active(events)


def test_matrix_offsets_leave_time_for_recipe_and_reset():
    runner = load_runner()

    assert runner.OFFSETS == (5, 60, 115, 170)
    assert runner.WINDOW_SECONDS == 225


def test_focus_loss_injection_result_is_finalized_only_for_focus_loss_runs(tmp_path):
    runner = load_runner()
    injection = tmp_path / "focus-loss-injection.json"
    injection.write_text(
        '{"focus_observation":{"uninterrupted_foreground_observed":true}}',
        encoding="utf-8",
    )
    manifest = {"focus_loss_injection": {}}

    runner.finalize_focus_loss_injection(tmp_path, manifest, exit_code=0)

    assert manifest["focus_loss_injection"]["status"] == "completed"
    assert manifest["focus_loss_injection"]["continuity"] == "uninterrupted_observed"


def test_lock_monitor_wait_uses_manual_unlock_timeout(tmp_path):
    runner = load_runner()

    class FakeProcess:
        def __init__(self):
            self.timeout = None

        def wait(self, timeout):
            self.timeout = timeout
            return 0

    process = FakeProcess()

    assert runner.wait_for_lock_screen_monitor(process, 300) == 0
    assert process.timeout == 315
