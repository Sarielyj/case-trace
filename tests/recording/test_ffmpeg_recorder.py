"""ffmpeg 录屏的命令构造与产物判定。

不碰真实录屏：抓屏依赖显示器与会话状态，在 CI 或远程 shell 里必然失败。
这里只保护两件容易改坏的事——命令行参数形态（gdigrab 的窗口/区域写法不一样）
和"什么产物算可用"的判定阈值。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.recording.ffmpeg_recorder import (
    CaptureTarget,
    EncoderChoice,
    FfmpegRecorder,
    RecordingResult,
    select_encoder,
)


def test_window_target_uses_title_input() -> None:
    target = CaptureTarget(window_title="Text - SampleScene", fps=30)
    args = target.input_args()

    assert args[:2] == ["-f", "gdigrab"]
    assert "-i" in args
    assert args[args.index("-i") + 1] == "title=Text - SampleScene"
    # 抓窗口时不该再带 offset/video_size：那是抓桌面区域才需要的参数。
    assert "-offset_x" not in args


def test_region_target_passes_offset_and_size() -> None:
    target = CaptureTarget(region=(100, 200, 800, 600))
    args = target.input_args()

    assert args[args.index("-offset_x") + 1] == "100"
    assert args[args.index("-offset_y") + 1] == "200"
    assert args[args.index("-video_size") + 1] == "800x600"
    assert args[-1] == "desktop"


def test_desktop_target_without_region() -> None:
    args = CaptureTarget().input_args()

    assert args[-1] == "desktop"
    assert "-video_size" not in args


def test_build_command_encodes_h264_mp4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "teaching_platform.recording.ffmpeg_recorder.select_encoder",
        lambda _path: EncoderChoice("libx264", "software", "test"),
    )
    recorder = FfmpegRecorder(ffmpeg=Path("ffmpeg"))
    command = recorder.build_command(tmp_path / "out.mp4", CaptureTarget(fps=25))

    assert command[0] == "ffmpeg"
    assert "libx264" in command
    assert command[command.index("-preset") + 1] == "veryfast"
    assert command[command.index("-crf") + 1] == "20"
    assert command[command.index("-framerate") + 1] == "25"
    assert command[-1].endswith("out.mp4")


@pytest.mark.parametrize(
    ("encoder", "expected_args"),
    [
        ("libx264", ["-preset", "veryfast", "-crf", "20"]),
        ("h264_nvenc", ["-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"]),
        ("h264_qsv", ["-preset", "veryfast", "-global_quality", "20"]),
        ("h264_amf", ["-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "20"]),
    ],
)
def test_encoder_quality_args_are_used_for_recording_and_probe(
    encoder: str, expected_args: list[str], tmp_path: Path
) -> None:
    from teaching_platform.recording.ffmpeg_recorder import _encoder_quality_args

    assert _encoder_quality_args(encoder) == expected_args
    recorder = FfmpegRecorder(ffmpeg=Path("ffmpeg"))
    command = recorder._build_command(
        tmp_path / "out.mp4", CaptureTarget(), EncoderChoice(encoder, "test", "test")
    )
    start = command.index("-c:v") + 2
    assert command[start : start + len(expected_args)] == expected_args


def test_select_encoder_prefers_available_hardware_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if "-encoders" in command:
            return subprocess.CompletedProcess(
                command, 0, " V..... h264_nvenc NVIDIA NVENC H.264 encoder\n V..... libx264 libx264 H.264 / AVC\n", ""
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("teaching_platform.recording.ffmpeg_recorder.subprocess.run", fake_run)

    choice = select_encoder(Path("ffmpeg"))

    assert choice.encoder == "h264_nvenc"
    assert choice.mode == "hardware"
    assert "初始化成功" in choice.reason
    assert len(calls) == 3
    assert "libx264" in calls[1]
    assert "color=c=black:s=1920x1080:r=30" in calls[2]
    assert calls[2][calls[2].index("-pix_fmt") + 1] == "yuv420p"


def test_select_encoder_falls_back_to_software_when_hardware_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "-encoders" in command:
            return subprocess.CompletedProcess(
                command, 0, " V..... h264_nvenc NVIDIA NVENC H.264 encoder\n V..... libx264 libx264 H.264 / AVC\n", ""
            )
        if "h264_nvenc" in command:
            return subprocess.CompletedProcess(command, 1, "", "No capable devices found")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("teaching_platform.recording.ffmpeg_recorder.subprocess.run", fake_run)

    choice = select_encoder(Path("ffmpeg"))

    assert choice.encoder == "libx264"
    assert choice.mode == "software"
    assert "回退" in choice.reason


def test_select_encoder_reports_when_software_fallback_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "-encoders" in command:
            return subprocess.CompletedProcess(
                command, 0, " V..... h264_nvenc NVIDIA NVENC H.264 encoder\n", ""
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("teaching_platform.recording.ffmpeg_recorder.subprocess.run", fake_run)

    choice = select_encoder(Path("ffmpeg"))

    assert choice.encoder == "h264_nvenc"
    assert choice.software_fallback_available is False
    assert "没有可验证的软件回退路径" in choice.reason


def test_record_retries_with_software_after_hardware_capture_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setup_live
) -> None:
    live, processes, _ = setup_live
    monkeypatch.setattr("teaching_platform.recording.ffmpeg_recorder.select_encoder",
                        lambda _: EncoderChoice("h264_amf", "hardware", "测试"))
    verify = live.verify_media
    def fail_hardware(path, exe):
        if "h264_amf" in path.name:
            raise PlatformError("MEDIA_DECODE_FAILED", "AMF device became unavailable")
        return verify(path, exe)
    monkeypatch.setattr(live, "verify_media", fail_hardware)
    out_path = tmp_path / "recording.mp4"
    result = FfmpegRecorder(ffmpeg=Path("ffmpeg")).record(out_path, CaptureTarget(), seconds=.02)
    assert result.encoder == "libx264"
    assert result.encoding_mode == "software"
    assert "AMF device became unavailable" in result.encoder_reason
    assert out_path.read_bytes() == b"media"
    assert len(processes) == 2
    assert len(result.attempts) == 2
    assert result.attempts[0].status == "failed"
    assert Path(result.attempts[0].path).is_file()
    assert result.attempts[1].status == "success"


def test_record_does_not_overwrite_existing_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from teaching_platform.recording import ffmpeg_recorder

    out_path = tmp_path / "recording.mp4"
    out_path.write_bytes(b"existing recording")

    def unexpected_ffmpeg(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("不应启动 ffmpeg")

    monkeypatch.setattr(
        ffmpeg_recorder.subprocess,
        "run",
        unexpected_ffmpeg,
    )

    with pytest.raises(PlatformError) as excinfo:
        FfmpegRecorder(ffmpeg=Path("ffmpeg")).record(out_path, CaptureTarget(), seconds=1)

    assert excinfo.value.code == "MEDIA_OUTPUT_EXISTS"
    assert out_path.read_bytes() == b"existing recording"


def test_result_usable_thresholds() -> None:
    good = RecordingResult(Path("a.mp4"), duration_s=5.0, fps=29.9, width=1920, height=1080, video_codec="h264")
    slow = RecordingResult(Path("b.mp4"), duration_s=5.0, fps=12.0, width=1920, height=1080, video_codec="h264")
    empty = RecordingResult(Path("c.mp4"), duration_s=0.0, fps=30.0, width=1920, height=1080, video_codec="h264")
    tiny = RecordingResult(Path("d.mp4"), duration_s=5.0, fps=30.0, width=320, height=240, video_codec="h264")

    assert good.usable is True
    assert slow.usable is False
    assert empty.usable is False
    assert tiny.usable is False


def test_result_requires_project_resolution_fps_and_complete_metadata() -> None:
    low_height = RecordingResult(
        Path("a.mp4"), 5.0, 30.0, 1920, 720, "h264"
    )
    low_fps = RecordingResult(
        Path("b.mp4"), 5.0, 25.0, 1920, 1080, "h264"
    )
    missing_fps = RecordingResult(
        Path("c.mp4"), 5.0, None, 1920, 1080, "h264"
    )
    short_clip = RecordingResult(
        Path("d.mp4"), 1.0, 30.0, 1920, 1080, "h264", expected_duration_s=5.0
    )

    assert low_height.usable is False
    assert low_fps.usable is False
    assert missing_fps.usable is False
    assert short_clip.usable is False


def test_missing_ffmpeg_reports_tool_missing(tmp_path: Path) -> None:
    recorder = FfmpegRecorder(ffmpeg=tmp_path / "not-there" / "ffmpeg.exe")

    with pytest.raises(PlatformError) as excinfo:
        recorder.record(tmp_path / "out.mp4", CaptureTarget(), seconds=1)

    assert excinfo.value.code == "MEDIA_TOOL_MISSING"
