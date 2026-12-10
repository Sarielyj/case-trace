from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from teaching_platform.recording.ffmpeg_recorder import (
    RecordingAttempt,
    RecordingResult,
)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "record_screen.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("record_screen_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_record_screen_reports_selected_encoding_mode(monkeypatch, capsys, tmp_path) -> None:
    record_screen = _load_script()
    class FakeRecorder:
        def __init__(self) -> None:
            pass

        def record(self, *_args, **_kwargs) -> RecordingResult:
            return RecordingResult(
                path=tmp_path / "recording.mp4",
                duration_s=5.0,
                fps=30.0,
                width=1920,
                height=1080,
                video_codec="h264",
                encoder="h264_amf",
                encoding_mode="hardware",
                encoder_reason="h264_amf 合成帧初始化成功",
                attempts=(RecordingAttempt("h264_amf", "hardware", str(tmp_path / "recording.mp4"), "success"),),
            )

    monkeypatch.setattr(record_screen, "FfmpegRecorder", FakeRecorder)
    monkeypatch.setattr(record_screen, "warmup_sleep", lambda _seconds: None)

    exit_code = record_screen.main(["--warmup", "0", "--out", str(tmp_path / "recording.mp4")])
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert result["encoder"] == "h264_amf"
    assert result["encoding_mode"] == "hardware"
    assert "初始化成功" in result["encoder_reason"]
    assert result["attempts"][0]["encoder"] == "h264_amf"
