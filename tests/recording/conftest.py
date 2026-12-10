import io
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from teaching_platform.recording import ffmpeg_recorder as fr


class CaptureInput(io.StringIO):
    def close(self):
        if not self.closed:
            self.saved = super().getvalue()
        super().close()

    def getvalue(self):
        return self.saved if self.closed else super().getvalue()


class Process:
    def __init__(self, command, *, frames=True, hang=False, exit_code=None):
        self.command = command
        self.stdout = io.StringIO("frame=1\nprogress=continue\n" if frames else "")
        self.stdin = CaptureInput()
        self.hang = hang
        self.exit_code = exit_code
        self.terminated = self.killed = False
        Path(command[-1]).write_bytes(b"media")

    def poll(self):
        return self.exit_code

    def wait(self, timeout):
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        self.exit_code = 0
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


@pytest.fixture
def process_type():
    return Process


@pytest.fixture
def setup_live(monkeypatch):
    from teaching_platform.recording import live
    processes = []
    options = {}
    def spawn(command, **kwargs):
        process = Process(command, **options)
        processes.append(process)
        return process
    monkeypatch.setattr(live.subprocess, "Popen", spawn)
    monkeypatch.setattr(live.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**12))
    monkeypatch.setattr(live, "find_ffprobe", lambda _: "ffprobe")
    monkeypatch.setattr(live, "verify_media", lambda *a: (SimpleNamespace(duration_s=1.0, fps=30., width=1920, height=1080, video_codec="h264", has_audio=False), (0., 33., 66.)))
    monkeypatch.setattr(fr, "select_encoder", lambda _: fr.EncoderChoice("libx264", "software", "测试"))
    return live, processes, options
