"""FFmpeg 的有限等待、进程回收和媒体核验；只在配方开始前允许回退。"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

from ..core.errors import PlatformError
from ..media.ffmpeg_tool import probe_media
from .base import RecordingSession, RecordingState


def find_ffprobe(ffmpeg: Path) -> str:
    sibling = ffmpeg.with_name("ffprobe.exe" if ffmpeg.suffix.lower() == ".exe" else "ffprobe")
    probe = str(sibling) if sibling.is_file() else shutil.which("ffprobe")
    if not probe:
        raise PlatformError("MEDIA_TOOL_MISSING", "生命周期核验需要 ffprobe，未找到同目录或 PATH 中的程序")
    return probe


def verify_media(path: Path, ffmpeg: Path):
    """完整解码并读回真实帧 PTS；不从平均帧率推导时间。"""
    info = probe_media(path, ffmpeg=ffmpeg)
    probe = find_ffprobe(ffmpeg)
    try:
        decode = subprocess.run([str(ffmpeg), "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough", "-enc_time_base", "demux", "-f", "null", "-"], capture_output=True, text=True, errors="replace", timeout=300)
        if decode.returncode != 0 or decode.stderr.strip():
            raise PlatformError("MEDIA_DECODE_FAILED", f"录像完整解码失败：{decode.stderr[-500:]}")
        result = subprocess.run([probe, "-v", "error", "-select_streams", "v:0", "-show_frames", "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(path)], capture_output=True, text=True, errors="replace", timeout=300)
        if result.returncode != 0 or result.stderr.strip():
            raise ValueError("ffprobe 读取帧失败")
        pts = tuple(float(frame["best_effort_timestamp_time"]) * 1000 for frame in json.loads(result.stdout)["frames"])
        if not pts or any(not math.isfinite(p) for p in pts) or any(b <= a for a, b in zip(pts, pts[1:])):
            raise ValueError("容器帧 PTS 无效")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        raise PlatformError("MEDIA_VERIFY_FAILED", f"无法完整核验录像：{exc}") from exc
    return info, pts


class LiveRecording:
    def __init__(self, owner, out_path, target, *, clock_id, expected_seconds=None,
                 startup_timeout=5.0, stop_timeout=10.0, min_free_bytes=256 * 1024**2,
                 max_seconds=1800.0, fixed_seconds=None):
        self.owner, self.out_path, self.target = owner, Path(out_path), target
        self.clock_id, self.expected_seconds = clock_id, expected_seconds
        self.fixed_seconds = fixed_seconds
        self.startup_timeout, self.stop_timeout = startup_timeout, stop_timeout
        self.min_free_bytes, self.max_seconds = min_free_bytes, max_seconds
        self.recording_id = uuid4().hex
        self.session = RecordingSession(self.recording_id)
        self.process = None
        self.reader = None
        self.log = None
        self.ready = threading.Event()
        self.lock = threading.RLock()
        self.attempts = []
        self.result = None
        self.anchor = {}
        self.attempt_path = self.out_path

    def _error(self, code, reason):
        return PlatformError(code, reason, details=[{"recording_id": self.recording_id, "attempts": [asdict(a) for a in self.attempts], "partial_path": str(self.attempt_path)}])

    def begin(self):
        from .ffmpeg_recorder import EncoderChoice, RecordingAttempt
        if not self.clock_id or self.startup_timeout <= 0 or self.stop_timeout <= 0 or self.max_seconds <= 0:
            raise ValueError("时钟标识与生命周期时限必须有效")
        if self.expected_seconds is not None and self.expected_seconds <= 0:
            raise ValueError("预计录制时长必须为正")
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        if self.out_path.exists():
            raise self._error("MEDIA_OUTPUT_EXISTS", "输出录像已存在，拒绝覆盖")
        # CRF 码率不固定：16 Mbps 只是预检估计，录制期间仍持续检查实际余量。
        estimated = 2 * 2_000_000 * (self.expected_seconds or self.max_seconds)
        if shutil.disk_usage(self.out_path.parent).free < self.min_free_bytes + estimated:
            raise self._error("MEDIA_DISK_LOW", "磁盘空间不足，录制未启动")
        find_ffprobe(self.owner.executable())
        selected = self.owner.encoder_choice()
        choices = [selected]
        if selected.mode == "hardware" and selected.software_fallback_available:
            choices.append(EncoderChoice("libx264", "software", "首帧前失败，回退软件编码"))
        for choice in choices:
            self.choice = choice
            self.session = RecordingSession(self.recording_id)
            self.session.starting()
            self.ready.clear()
            self.process = None
            self.reader = None
            self.first_frame_ns = None
            self.attempt_path = self.out_path.with_name(f"{self.out_path.stem}.{choice.encoder}.{uuid4().hex}{self.out_path.suffix}")
            self.log = self.attempt_path.with_suffix(self.attempt_path.suffix + ".log").open("w", encoding="utf-8")
            command = self.owner._build_command(self.attempt_path, self.target, choice)
            command[-1:-1] = ["-progress", "pipe:1", "-stats_period", "0.05", "-nostats", "-an", "-bf", "0", "-g", str(self.target.fps * 2), "-fps_mode", "passthrough", "-enc_time_base", "1:1000"]
            if self.fixed_seconds is not None:
                command[-1:-1] = ["-t", f"{self.fixed_seconds:.6f}"]
            self.spawn_ns = time.monotonic_ns()
            try:
                self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.reader = threading.Thread(target=self._read_progress, daemon=True)
                self.reader.start()
                deadline = time.monotonic() + self.startup_timeout
                while not self.ready.wait(.02):
                    if self.process.poll() is not None or time.monotonic() >= deadline:
                        raise self._error("MEDIA_START_FAILED", "未在时限内收到有效帧回执")
                if self.first_frame_ns is None or (self.process.poll() is not None and not (self.fixed_seconds is not None and self.process.poll() == 0)):
                    raise self._error("MEDIA_START_FAILED", "首帧确认前录制进程退出")
                self.anchor = {"first_frame_low_ns": self.spawn_ns, "first_frame_high_ns": self.first_frame_ns, "clock_id": self.clock_id}
                self.session.first_frame()
                return self
            except (OSError, PlatformError) as exc:
                self.session.failed(str(exc))
                self._reap()
                self.attempts.append(RecordingAttempt(choice.encoder, choice.mode, str(self.attempt_path), "failed", str(exc)))
            except BaseException as exc:
                self.session.aborted(type(exc).__name__)
                try:
                    self._reap()
                except Exception as cleanup:
                    exc.add_note(f"录制清理失败：{cleanup}")
                raise
        raise self._error("MEDIA_START_FAILED", "所有首帧启动路径均失败；诊断片段已保留")

    def _read_progress(self):
        try:
            for line in self.process.stdout:
                if line.startswith("frame=") and int(line.split("=", 1)[1].strip()) > 0 and self.first_frame_ns is None:
                    self.first_frame_ns = time.monotonic_ns()
                    self.ready.set()
        except (OSError, ValueError):
            self.ready.set()

    def _close_streams(self):
        if self.reader and self.reader.ident is not None:
            self.reader.join(timeout=2)
        if self.log:
            self.log.close()
        if self.process:
            # 进程回收后关闭管道，防止重复运行累积句柄。
            for stream in (self.process.stdout, self.process.stdin):
                if stream:
                    stream.close()

    def _reap(self):
        try:
            if self.process:
                if self.process.poll() is None:
                    self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
        finally:
            self._close_streams()

    def status(self):
        with self.lock:
            if self.session.state in {RecordingState.FAILED, RecordingState.ABORTED}:
                raise self._error("MEDIA_CAPTURE_FAILED", self.session.error or "录制已失败")
            if self.session.state is RecordingState.RECORDING:
                reason = None
                if self.process.poll() is not None and not (self.fixed_seconds is not None and self.process.poll() == 0):
                    reason = "capture_process_exited"
                elif shutil.disk_usage(self.out_path.parent).free < self.min_free_bytes:
                    reason = "disk_low"
                elif (time.monotonic_ns() - self.first_frame_ns) / 1e9 > self.max_seconds:
                    reason = "maximum_duration_exceeded"
                if reason:
                    self.session.failed(reason)
                    self._reap()
                    raise self._error("MEDIA_CAPTURE_FAILED", reason)
            return {"state": self.session.state.value, "recording_id": self.recording_id}

    def stop(self):
        from .ffmpeg_recorder import RecordingAttempt, RecordingResult
        with self.lock:
            if self.result:
                return self.result
            self.status()
            self.session.stopping()
            stop_ns = time.monotonic_ns()
            try:
                if self.process.poll() is None:
                    self.process.stdin.write("q\n")
                    self.process.stdin.flush()
                ack_ns = time.monotonic_ns()
                code = self.process.wait(timeout=self.stop_timeout)
                self._close_streams()
                if code != 0:
                    raise self._error("MEDIA_STOP_FAILED", f"录制停止退出码：{code}")
                info, pts = verify_media(self.attempt_path, self.owner.executable())
                result = RecordingResult(self.out_path, info.duration_s, info.fps, info.width, info.height, info.video_codec,
                                         encoder=self.choice.encoder, encoding_mode=self.choice.mode, encoder_reason=self.choice.reason,
                                         expected_duration_s=self.expected_seconds, media_valid=True,
                                         frame_pts_ms=pts, anchor=self.anchor, recording_id=self.recording_id)
                if not result.usable or info.has_audio:
                    raise self._error("MEDIA_OUTPUT_INVALID", "录像元数据或无音频要求未满足")
                # 同目录硬链接原子发布且拒绝覆盖；中途磁盘错误不会留下半份正式输出。
                os.link(self.attempt_path, self.out_path)
                self.attempts.append(RecordingAttempt(self.choice.encoder, self.choice.mode, str(self.out_path), "success"))
                result = replace(result, attempts=tuple(self.attempts), stop_dispatch_ms=(ack_ns - stop_ns) / 1e6,
                                 finalize_ms=(time.monotonic_ns() - stop_ns) / 1e6)
                self.session.finalized(artifact_id=self.recording_id, frame_count=len(pts), duration_ms=round(info.duration_s * 1000))
                self.result = result
                return result
            except (OSError, subprocess.SubprocessError, PlatformError, ValueError) as exc:
                self.session.failed(str(exc))
                self._reap()
                self.attempts.append(RecordingAttempt(self.choice.encoder, self.choice.mode, str(self.attempt_path), "failed", str(exc)))
                raise self._error("MEDIA_STOP_FAILED", str(exc)) from exc

    def abort(self, reason):
        with self.lock:
            if self.session.state not in {RecordingState.FINALIZED, RecordingState.FAILED}:
                self.session.aborted(reason)
            self._reap()
