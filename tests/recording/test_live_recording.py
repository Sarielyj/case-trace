from pathlib import Path
from types import SimpleNamespace
import pytest
from teaching_platform.core.errors import PlatformError
from teaching_platform.recording import ffmpeg_recorder as fr


def test_lifecycle_waits_for_frame_then_stops_and_verifies(setup_live, tmp_path):
    live, processes, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock")
    assert recorder.status()["state"] == "recording"
    result = recorder.stop()
    assert processes[0].stdin.getvalue() == "q\n"
    assert result.media_valid
    assert result.frame_pts_ms == (0., 33., 66.)
    assert result.path.read_bytes() == b"media"
    assert handle.session.publishable
    assert result.anchor["first_frame_high_ns"] >= result.anchor["first_frame_low_ns"]
    command = processes[0].command
    assert command[command.index("-enc_time_base") + 1] == "1:1000"


def test_start_timeout_never_returns_recording(setup_live, tmp_path):
    _, processes, options = setup_live
    options["frames"] = False
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    with pytest.raises(PlatformError):
        recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock", startup_timeout=.02)
    assert processes[0].terminated
    assert not (tmp_path / "out.mkv").exists()


def test_stop_timeout_reaps_and_does_not_publish(setup_live, tmp_path):
    _, processes, options = setup_live
    options["hang"] = True
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock", stop_timeout=.01)
    with pytest.raises(PlatformError):
        recorder.stop()
    assert processes[0].killed
    assert not handle.session.publishable
    assert not (tmp_path / "out.mkv").exists()


def test_mid_capture_exit_is_failed_without_retry(setup_live, tmp_path):
    _, processes, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock")
    processes[0].exit_code = 1
    with pytest.raises(PlatformError):
        recorder.status()
    assert len(processes) == 1
    assert not handle.session.publishable


def test_disk_guard_aborts_capture(setup_live, tmp_path, monkeypatch):
    live, processes, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock")
    monkeypatch.setattr(live.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(PlatformError):
        recorder.status()
    assert processes[0].terminated
    assert not handle.session.publishable


def test_preflight_disk_full_does_not_spawn(setup_live, tmp_path, monkeypatch):
    live, processes, _ = setup_live
    monkeypatch.setattr(live.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(PlatformError):
        fr.FfmpegRecorder(Path("ffmpeg")).start(tmp_path / "x.mkv", fr.CaptureTarget(), clock_id="clock")
    assert not processes


def test_abort_keeps_partial_and_is_repeatable(setup_live, tmp_path):
    _, processes, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "x.mkv", fr.CaptureTarget(), clock_id="clock")
    recorder.abort("cancelled")
    recorder.abort("other")
    assert handle.session.error == "cancelled"
    assert handle.attempt_path.is_file()
    assert processes[0].terminated


def test_decode_failure_cannot_publish(setup_live, tmp_path, monkeypatch):
    live, _, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock")
    def fail(*_):
        raise PlatformError("MEDIA_DECODE_FAILED", "测试损坏媒体")
    monkeypatch.setattr(live, "verify_media", fail)
    with pytest.raises(PlatformError):
        recorder.stop()
    assert not handle.session.publishable
    assert not (tmp_path / "out.mkv").exists()


def test_atomic_publish_failure_preserves_partial_without_final_output(setup_live, tmp_path, monkeypatch):
    live, _, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock")

    def fail_publish(*_):
        raise OSError("injected atomic publish failure")

    monkeypatch.setattr(live.os, "link", fail_publish)
    with pytest.raises(PlatformError) as excinfo:
        recorder.stop()

    assert excinfo.value.code == "MEDIA_STOP_FAILED"
    assert not (tmp_path / "out.mkv").exists()
    assert handle.attempt_path.is_file()
    assert not handle.session.publishable


def test_fixed_duration_retries_media_failure_with_software(setup_live, tmp_path, monkeypatch):
    live, processes, _ = setup_live
    monkeypatch.setattr(fr, "select_encoder", lambda _: fr.EncoderChoice("h264_amf", "hardware", "测试"))
    verify = live.verify_media
    def fail_hardware(path, exe):
        if "h264_amf" in path.name:
            raise PlatformError("MEDIA_DECODE_FAILED", "AMF 失败")
        return verify(path, exe)
    monkeypatch.setattr(live, "verify_media", fail_hardware)
    result = fr.FfmpegRecorder(Path("ffmpeg")).record(tmp_path / "out.mkv", fr.CaptureTarget(), seconds=.02)
    assert result.encoder == "libx264"
    assert len(processes) == 2
    assert len(result.attempts) == 2
    assert result.attempts[0].status == "failed"
    assert "AMF" in result.encoder_reason


def test_start_can_retry_before_first_frame(setup_live, tmp_path, monkeypatch, process_type):
    live, processes, _ = setup_live
    monkeypatch.setattr(fr, "select_encoder", lambda _: fr.EncoderChoice("h264_amf", "hardware", "测试"))
    def spawn(command, **kwargs):
        process = process_type(command, frames="libx264" in command, exit_code=1 if "h264_amf" in command else None)
        processes.append(process)
        return process
    monkeypatch.setattr(live.subprocess, "Popen", spawn)
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    handle = recorder.start(tmp_path / "out.mkv", fr.CaptureTarget(), clock_id="clock")
    assert handle.choice.encoder == "libx264"
    assert len(processes) == 2
    recorder.abort("test_done")


def test_fixed_duration_keeps_ffmpeg_duration_limit(setup_live, tmp_path):
    _, processes, _ = setup_live
    fr.FfmpegRecorder(Path("ffmpeg")).record(tmp_path / "fixed.mkv", fr.CaptureTarget(), seconds=.02)
    command = processes[0].command
    assert command[command.index("-t") + 1] == "0.020000"


def test_unexpected_success_exit_is_still_failure_for_live_capture(setup_live, tmp_path):
    _, processes, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    recorder.start(tmp_path / "live.mkv", fr.CaptureTarget(), clock_id="clock")
    processes[0].exit_code = 0
    with pytest.raises(PlatformError):
        recorder.stop()


def test_missing_ffprobe_prevents_capture_before_recipe_can_start(setup_live, tmp_path, monkeypatch):
    live, processes, _ = setup_live
    def missing(_):
        raise PlatformError("MEDIA_TOOL_MISSING", "缺少 ffprobe")
    monkeypatch.setattr(live, "find_ffprobe", missing, raising=False)
    with pytest.raises(PlatformError):
        fr.FfmpegRecorder(Path("ffmpeg")).start(tmp_path / "missing.mkv", fr.CaptureTarget(), clock_id="clock")
    assert not processes


def test_standalone_capture_interruption_reaps_child(setup_live, tmp_path, monkeypatch):
    _, processes, _ = setup_live
    recorder = fr.FfmpegRecorder(Path("ffmpeg"))
    interruption = KeyboardInterrupt("用户停止")
    def interrupt():
        raise interruption
    monkeypatch.setattr(recorder, "status", interrupt)
    with pytest.raises(KeyboardInterrupt) as exc:
        recorder.record(tmp_path / "interrupted.mkv", fr.CaptureTarget(), seconds=.02)
    assert exc.value is interruption
    assert processes[0].terminated
