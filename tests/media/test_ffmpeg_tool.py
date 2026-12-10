from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.media import (
    FFMPEG_ENV,
    extract_frame,
    find_ffmpeg,
    media_tool_info,
    probe_media,
    summarise_failure,
)
from teaching_platform.media.ffmpeg_tool import parse_media_info

# 真实 `ffmpeg -i` 输出的一段（h264 + aac，来自 samples/unity-p0 的代理录屏）。
SAMPLE_STDERR = """Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'recording.mp4':
  Metadata:
    major_brand     : isom
  Duration: 00:05:49.19, start: 0.000000, bitrate: 4144 kb/s
  Stream #0:0[0x1](und): Video: h264 (Main) (avc1 / 0x31637661), yuv420p(progressive), 2528x1440 [SAR 1:1 DAR 79:45], 3989 kb/s, 29.92 fps, 59.94 tbr, 30k tbn, start 0.050033 (default)
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 48000 Hz, stereo, fltp, 128 kb/s (default)
At least one output file must be specified
"""


def test_parse_media_info_reads_duration_size_fps_and_codecs() -> None:
    info = parse_media_info(SAMPLE_STDERR, path="recording.mp4")

    assert info.path == "recording.mp4"
    assert info.duration_s == pytest.approx(349.19)
    assert (info.width, info.height) == (2528, 1440)
    assert info.short_side == 1440
    assert info.fps == pytest.approx(29.92)
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert info.has_audio is True


def test_parse_media_info_without_duration_reports_none_not_zero() -> None:
    """没有 Duration 行（录制被强杀的残片）必须报 None，让调用方判失败。"""

    info = parse_media_info(
        "Input #0, mov,mp4, from 'broken.mp4':\n"
        "  Stream #0:0(und): Video: h264, yuv420p, 1280x720, 30 fps\n"
    )

    assert info.duration_s is None
    assert (info.width, info.height) == (1280, 720)
    assert info.has_audio is False
    assert info.audio_codec is None


def test_parse_media_info_keeps_unknown_fields_as_none() -> None:
    info = parse_media_info("no streams here")

    assert info.duration_s is None
    assert info.width is None
    assert info.fps is None
    assert info.video_codec is None


def test_to_dict_is_json_safe() -> None:
    payload = parse_media_info(SAMPLE_STDERR, path="a.mp4").to_dict()

    assert payload["duration_s"] == pytest.approx(349.19)
    assert payload["path"] == "a.mp4"
    assert "raw" not in payload


def test_summarise_failure_skips_stream_lines() -> None:
    text = "Stream #0:0(und): Video: h264\n[error] Invalid data found\nfoo.mp4: No such file"

    summary = summarise_failure(text)

    assert "Video" not in summary
    assert "Invalid data found" in summary


def test_probe_media_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(PlatformError) as excinfo:
        probe_media(tmp_path / "nope.mp4")

    assert excinfo.value.code == "MEDIA_PATH_MISSING"


def test_probe_media_uses_explicit_ffmpeg_binary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from teaching_platform.media import ffmpeg_tool

    media = tmp_path / "sample.mp4"
    media.write_bytes(b"media")
    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        text = (
            "Duration: 00:00:05.00, start: 0.000000, bitrate: 100 kb/s\n"
            "Stream #0:0: Video: h264, yuv420p, 1920x1080, 30 fps\n"
        )
        return subprocess.CompletedProcess(command, 1, "", text)

    monkeypatch.setattr(ffmpeg_tool.subprocess, "run", fake_run)

    info = ffmpeg_tool.probe_media(media, ffmpeg=Path("selected-ffmpeg.exe"))

    assert commands[0][0] == "selected-ffmpeg.exe"
    assert info.video_codec == "h264"


def test_find_ffmpeg_prefers_explicit_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / ("ffmpeg.exe" if shutil.which("ffmpeg") else "ffmpeg")
    fake.write_bytes(b"#!/bin/sh\n")
    monkeypatch.setenv(FFMPEG_ENV, str(fake))

    path, source = find_ffmpeg()

    assert path == fake
    assert source == "env"


def _require_ffmpeg() -> Path:
    try:
        return find_ffmpeg()[0]
    except PlatformError:  # pragma: no cover - 干净机器上跳过
        pytest.skip("本机没有 ffmpeg，跳过需要二进制的用例")


def test_media_tool_info_reports_path_version_sha256() -> None:
    _require_ffmpeg()

    info = media_tool_info()

    assert Path(str(info["path"])).is_file()
    assert str(info["version"]).startswith("ffmpeg version")
    assert len(str(info["sha256"])) == 64


def test_probe_media_reads_a_real_file(project_root: Path) -> None:
    _require_ffmpeg()
    sample = project_root / "samples" / "unity-p0" / "Logs" / "p0-U03-agent-GUI.mp4"
    if not sample.is_file():
        pytest.skip("样本录屏不在仓库里")

    info = probe_media(sample)

    assert info.duration_s and info.duration_s > 60
    assert info.width and info.height
    assert info.fps and info.fps > 20
    assert info.video_codec == "h264"


def test_extract_frame_writes_a_png(project_root: Path, tmp_path: Path) -> None:
    _require_ffmpeg()
    sample = project_root / "samples" / "unity-p0" / "Logs" / "p0-U03-agent-GUI.mp4"
    if not sample.is_file():
        pytest.skip("样本录屏不在仓库里")

    out = extract_frame(sample, 3.0, tmp_path / "frame.png")

    assert out.is_file()
    assert out.stat().st_size > 1000
