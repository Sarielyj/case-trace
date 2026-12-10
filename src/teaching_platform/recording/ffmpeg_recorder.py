"""用 ffmpeg 直接录屏，替代对 OBS 的依赖。

为什么不再依赖 OBS：OBS 的本机安装路径随版本与安装方式变化（本机在 Steam 库里），
还要另配场景、输出目录与启动参数；而 P7 只需要"一段不剪辑、可复核分辨率与帧率的
屏幕录像"。ffmpeg 的 `gdigrab` 输入设备直接抓屏或抓某个窗口，命令行即可复现，
产物用同一条 ffmpeg 的 `-i` 就能复核——证据链少一个外部程序。

边界：这里录的是**屏幕**，不是"应用内部状态"。它不能证明平台执行了动作，
只能证明"屏幕上发生过什么"；动作是否发生由证据库与检查点判定。
"""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from ..core.errors import PlatformError
from ..media.ffmpeg_tool import find_ffmpeg

_HARDWARE_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf")
_ENCODER_LINE = re.compile(r"^\s*V\S*\s+(h264_(?:nvenc|qsv|amf)|libx264)\s", re.MULTILINE)


def _encoder_quality_args(encoder: str) -> list[str]:
    profiles = {
        "libx264": ["-preset", "veryfast", "-crf", "20"],
        "h264_nvenc": ["-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"],
        "h264_qsv": ["-preset", "veryfast", "-global_quality", "20"],
        "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "20"],
    }
    return profiles[encoder]


@dataclass(frozen=True)
class EncoderChoice:
    encoder: str
    mode: str
    reason: str
    software_fallback_available: bool = True


def _encoder_works(ffmpeg: Path, encoder: str) -> bool:
    """用合成测试帧验证编码器可初始化，不采集用户桌面。"""

    command = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=1920x1080:r=30",
        "-frames:v",
        "1",
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        encoder,
        *_encoder_quality_args(encoder),
        "-f",
        "null",
        "-",
    ]
    try:
        result = subprocess.run(
            command, check=False, capture_output=True, text=True, errors="replace", timeout=15
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def select_encoder(ffmpeg: Path) -> EncoderChoice:
    """优先选择能实际初始化的硬件编码器，否则使用 libx264。"""

    try:
        result = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-encoders"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
        listed = set(_ENCODER_LINE.findall((result.stdout or "") + (result.stderr or "")))
    except OSError as exc:
        raise PlatformError(
            "MEDIA_TOOL_MISSING",
            f"找不到或无法启动 ffmpeg：{exc}",
            retry_policy="after_fix",
        ) from exc
    except subprocess.SubprocessError:
        listed = set()

    software_available = "libx264" in listed and _encoder_works(ffmpeg, "libx264")

    for encoder in _HARDWARE_ENCODERS:
        if encoder in listed and _encoder_works(ffmpeg, encoder):
            reason = f"{encoder} 合成帧初始化成功"
            if not software_available:
                reason += "；当前 FFmpeg 没有可验证的软件回退路径"
            return EncoderChoice(encoder, "hardware", reason, software_available)

    if software_available:
        return EncoderChoice("libx264", "software", "硬件编码不可用或初始化失败，已回退到 libx264")
    raise PlatformError(
        "MEDIA_ENCODER_UNAVAILABLE",
        "没有可用的硬件编码器或 libx264 软件编码器",
        retry_policy="after_fix",
    )


@dataclass(frozen=True)
class CaptureTarget:
    """录什么。

    `window_title` 与 `region` 二选一：给标题就让 gdigrab 只抓那个窗口
    （录 Unity 编辑器时用它），给矩形就抓桌面上的固定区域。
    """

    window_title: str | None = None
    region: tuple[int, int, int, int] | None = None
    fps: int = 30

    def input_args(self) -> list[str]:
        args = ["-f", "gdigrab", "-framerate", str(self.fps)]
        if self.window_title:
            args += ["-i", f"title={self.window_title}"]
            return args
        if self.region:
            left, top, width, height = self.region
            args += [
                "-offset_x",
                str(left),
                "-offset_y",
                str(top),
                "-video_size",
                f"{width}x{height}",
            ]
        args += ["-i", "desktop"]
        return args


@dataclass(frozen=True)
class RecordingResult:
    path: Path
    duration_s: float | None
    fps: float | None
    width: int | None
    height: int | None
    video_codec: str | None
    encoder: str = "libx264"
    encoding_mode: str = "software"
    encoder_reason: str = ""
    expected_duration_s: float | None = None
    attempts: tuple[RecordingAttempt, ...] = ()
    media_valid: bool = False
    recording_id: str = ""
    frame_pts_ms: tuple[float, ...] = ()
    anchor: dict = field(default_factory=dict)
    stop_dispatch_ms: float | None = None
    finalize_ms: float | None = None

    @property
    def usable(self) -> bool:
        """能不能当"可复核的录制产物"用。

        项目标准档要求 1920×1080、接近 30fps 的 H.264 录像；
        低分辨率档需要另行定义验收标准，不能在这里冒充标准档通过。
        """

        if (
            self.duration_s is None
            or self.fps is None
            or self.width is None
            or self.height is None
            or self.video_codec is None
        ):
            return False
        minimum_duration = (
            self.expected_duration_s * 0.9 if self.expected_duration_s is not None else 0
        )
        return (
            self.duration_s > 0
            and self.duration_s >= minimum_duration
            and self.width >= 1920
            and self.height >= 1080
            and self.fps >= 29.0
            and self.video_codec == "h264"
        )


@dataclass(frozen=True)
class RecordingAttempt:
    encoder: str
    mode: str
    path: str
    status: str
    error: str | None = None


class FfmpegRecorder:
    """一次录制 = 起一个 ffmpeg 进程，停止时向 stdin 写 `q` 再等它收尾。

    为什么用 `q` 而不是 kill：kill 会让 mp4 缺 moov box，产出一个打不开的文件，
    而且探针读不到时长——恰恰毁掉"可复核"这个唯一要求。
    """

    def __init__(self, ffmpeg: Path | None = None) -> None:
        self._ffmpeg = ffmpeg
        self._encoder_choice: EncoderChoice | None = None
        self._live = None

    def start(self, out_path: Path, target: CaptureTarget, *, clock_id: str, **options):
        from .live import LiveRecording
        if self._live and self._live.session.state.value in {"starting", "recording", "stopping"}:
            raise PlatformError("MEDIA_ALREADY_RECORDING", "已有活动录制")
        self._live = LiveRecording(self, out_path, target, clock_id=clock_id, **options)
        return self._live.begin()

    def status(self):
        if self._live is None:
            raise PlatformError("MEDIA_NOT_STARTED", "录制尚未开始")
        return self._live.status()

    def stop(self):
        if self._live is None:
            raise PlatformError("MEDIA_NOT_STARTED", "录制尚未开始")
        return self._live.stop()

    def abort(self, reason: str):
        if self._live:
            self._live.abort(reason)

    def executable(self) -> Path:
        if self._ffmpeg is not None:
            return self._ffmpeg
        return find_ffmpeg()[0]

    def encoder_choice(self) -> EncoderChoice:
        if self._encoder_choice is None:
            self._encoder_choice = select_encoder(self.executable())
        return self._encoder_choice

    def build_command(self, out_path: Path, target: CaptureTarget) -> list[str]:
        choice = self.encoder_choice()
        return self._build_command(out_path, target, choice)

    def _build_command(
        self, out_path: Path, target: CaptureTarget, choice: EncoderChoice
    ) -> list[str]:
        return [
            str(self.executable()),
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            *target.input_args(),
            "-c:v",
            choice.encoder,
            *_encoder_quality_args(choice.encoder),
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_path),
        ]

    def record(self, out_path: Path, target: CaptureTarget, *, seconds: float) -> RecordingResult:
        """固定时长采集复用生命周期；仅此无配方入口允许整段软件重试。"""
        import math
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("录制时长必须是有限正数")
        original = self._encoder_choice
        prior_attempts = []
        failure = None
        try:
            for attempt in range(2):
                try:
                    handle = self.start(out_path, target, clock_id=f"fixed-{uuid4().hex}",
                                        expected_seconds=seconds, max_seconds=max(1800, seconds + 1), fixed_seconds=seconds)
                    deadline = time.monotonic() + seconds
                    while time.monotonic() < deadline and handle.process.poll() is None:
                        self.status()
                        time.sleep(min(.05, max(0, deadline - time.monotonic())))
                    result = self.stop()
                    reason = result.encoder_reason if failure is None else f"{failure}；已回退到 {result.encoder}"
                    return replace(result, attempts=tuple(prior_attempts) + result.attempts, encoder_reason=reason)
                except PlatformError as exc:
                    failure = str(exc)
                    active = self._live
                    can_retry = (attempt == 0 and active is not None
                                 and getattr(active, "choice", None) is not None
                                 and active.choice.mode == "hardware"
                                 and active.choice.software_fallback_available
                                 and exc.code not in {"MEDIA_OUTPUT_EXISTS", "MEDIA_DISK_LOW", "MEDIA_TOOL_MISSING"})
                    if active:
                        self.abort(failure)
                        prior_attempts.extend(active.attempts)
                    if not can_retry:
                        raise
                    self._encoder_choice = EncoderChoice("libx264", "software", "固定时长采集失败后软件重试")
                except BaseException as exc:
                    try:
                        self.abort(type(exc).__name__)
                    except Exception as cleanup:
                        exc.add_note(f"录制清理失败：{cleanup}")
                    raise
            raise AssertionError("录制重试次数超出边界")
        finally:
            self._encoder_choice = original


def warmup_sleep(seconds: float = 1.0) -> None:
    """给窗口一点时间稳定：抓屏的第一帧常常是没画完的窗口。"""

    time.sleep(seconds)
