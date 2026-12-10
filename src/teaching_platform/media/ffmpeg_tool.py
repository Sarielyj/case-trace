"""ffmpeg 定位、媒体探针与抽帧。

为什么不用 ffprobe：本机只保证有一个 ffmpeg 二进制（imageio-ffmpeg 自带的那份），
ffprobe 从来没装过。`ffmpeg -i` 的 stderr 里已经包含时长、分辨率、帧率、编码，
解析它就够 P0-A 的收片判定与 P7 的录制校验用，少一个外部依赖。

为什么把 exe 复制进 `tools/ffmpeg/`：`.venv` 里的那份随虚拟环境重建而消失，
而录制产物的证据要能复查——路径与 sha256 一起写进 profile，才谈得上可复现。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .. import env_paths
from ..core.errors import PlatformError

#: 环境变量：显式指定 ffmpeg 可执行文件，优先级最高（测试与多版本共存时用）。
FFMPEG_ENV = "TEACHING_FFMPEG"

#: 仓库内相对路径：`tools/ffmpeg/`。
FFMPEG_RELATIVE_DIR = Path("tools") / "ffmpeg"

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_VIDEO_RE = re.compile(r"Stream #\d+:\d+.*?: Video: ([A-Za-z0-9_]+)")
_AUDIO_RE = re.compile(r"Stream #\d+:\d+.*?: Audio: ([A-Za-z0-9_]+)")
_SIZE_RE = re.compile(r",\s*(\d{2,5})x(\d{2,5})[\s,\[]")
_FPS_RE = re.compile(r"([\d.]+)\s+fps")

_SHA_CACHE: dict[str, str] = {}
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class MediaInfo:
    """一条媒体文件的可用元数据。

    `duration_s` 缺失表示容器没写时长（录制中断的残片常常如此），调用方应当
    把它当作失败而不是 0 —— 0 会被下游当成"合法但极短"。
    """

    path: str
    duration_s: float | None
    width: int | None
    height: int | None
    fps: float | None
    video_codec: str | None
    audio_codec: str | None
    has_audio: bool
    raw: str = field(default="", repr=False)

    @property
    def short_side(self) -> int | None:
        if self.width is None or self.height is None:
            return None
        return min(self.width, self.height)

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "duration_s": self.duration_s,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "has_audio": self.has_audio,
        }


def _repo_root() -> Path:
    """仓库根（`src/teaching_platform/media/ffmpeg_tool.py` 往上四层）。"""

    return Path(__file__).resolve().parents[3]


def _candidates() -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    override = os.environ.get(FFMPEG_ENV, "").strip()
    if override:
        found.append(("env", Path(override)))
    # 正式位在仓库之外（`D:\project\Environment\ffmpeg`）：二进制不进 git，
    # 也不会随分支切换消失。`env_paths` 是唯一权威，这里不再自己拼路径。
    found.append(("env_root", env_paths.ffmpeg_exe()))
    # 旧位置：早先放在仓库 tools/ffmpeg 下，保留兼容。
    legacy = _repo_root() / FFMPEG_RELATIVE_DIR / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    found.append(("tools", legacy))
    which = shutil.which("ffmpeg")
    if which:
        found.append(("path", Path(which)))
    try:  # imageio-ffmpeg 自带的二进制：兜底，不写入证据
        import imageio_ffmpeg  # type: ignore[import-not-found]

        found.append(("imageio", Path(imageio_ffmpeg.get_ffmpeg_exe())))
    except Exception:
        _LOGGER.debug("imageio-ffmpeg fallback is unavailable", exc_info=True)
    return found


def find_ffmpeg() -> tuple[Path, str]:
    """返回 (可执行文件路径, 来源)。来源取值 env/tools/path/imageio。"""

    for source, candidate in _candidates():
        try:
            if candidate and candidate.is_file():
                return candidate, source
        except OSError:  # 盘符不存在等
            continue
    raise PlatformError(
        "MEDIA_TOOL_MISSING",
        "找不到 ffmpeg：可设置环境变量 "
        f"{FFMPEG_ENV}，或把二进制放到 {FFMPEG_RELATIVE_DIR / 'ffmpeg.exe'}",
        retry_policy="after_fix",
    )


def _sha256(path: Path) -> str:
    key = str(path)
    cached = _SHA_CACHE.get(key)
    if cached:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    _SHA_CACHE[key] = value
    return value


def _run_version(exe: Path) -> str:
    try:
        proc = subprocess.run(
            [str(exe), "-version"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PlatformError("MEDIA_TOOL_BROKEN", f"ffmpeg 无法执行：{exc}") from exc
    first = (proc.stdout or proc.stderr or "").splitlines()
    return first[0].strip() if first else ""


def media_tool_info() -> dict[str, object]:
    """ffmpeg 的证据三元组：路径、版本、sha256。写进 profile 用。"""

    exe, source = find_ffmpeg()
    return {
        "path": str(exe),
        "source": source,
        "version": _run_version(exe),
        "sha256": _sha256(exe),
    }


def parse_media_info(text: str, *, path: str = "") -> MediaInfo:
    """从 `ffmpeg -i` 的 stderr 文本里解析元数据。

    单独抽出来是为了能在没有二进制的机器上测：给定一段真实输出，断言解析结果。
    """

    duration_s: float | None = None
    match = _DURATION_RE.search(text)
    if match:
        hours, minutes, seconds = match.groups()
        duration_s = int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    video_codec = None
    width = height = None
    fps = None
    for line in text.splitlines():
        if "Video:" not in line:
            continue
        codec = _VIDEO_RE.search(line)
        if codec:
            video_codec = codec.group(1)
        size = _SIZE_RE.search(line)
        if size:
            width, height = int(size.group(1)), int(size.group(2))
        rate = _FPS_RE.search(line)
        if rate:
            try:
                fps = float(rate.group(1))
            except ValueError:
                fps = None
        break

    audio_codec = None
    for line in text.splitlines():
        if "Audio:" not in line:
            continue
        found = _AUDIO_RE.search(line)
        if found:
            audio_codec = found.group(1)
            break

    return MediaInfo(
        path=path,
        duration_s=duration_s,
        width=width,
        height=height,
        fps=fps,
        video_codec=video_codec,
        audio_codec=audio_codec,
        has_audio=audio_codec is not None,
        raw=text,
    )


def summarise_failure(text: str, limit: int = 3) -> str:
    """挑出 stderr 里像错误的那几行，给证据用。"""

    interesting = [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not line.strip().startswith("Stream #")
    ]
    tail = interesting[-limit:]
    return " | ".join(tail)


def probe_media(path: str | Path, *, ffmpeg: str | Path | None = None) -> MediaInfo:
    """读媒体元数据；可指定与录制相同的 FFmpeg，避免跨二进制复核。"""

    target = Path(path)
    if not target.is_file():
        raise PlatformError("MEDIA_PATH_MISSING", f"媒体文件不存在：{target}")
    exe = Path(ffmpeg) if ffmpeg is not None else find_ffmpeg()[0]
    try:
        proc = subprocess.run(
            [str(exe), "-hide_banner", "-i", str(target)],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PlatformError("MEDIA_PROBE_FAILED", f"调用 ffmpeg 失败：{exc}") from exc
    # 只给 `-i` 不给输出时 ffmpeg 固定以 1 退出，这不是错误，所以不看 returncode。
    text = (proc.stderr or "") + (proc.stdout or "")
    info = parse_media_info(text, path=str(target))
    if info.video_codec is None and info.duration_s is None:
        raise PlatformError(
            "MEDIA_PROBE_FAILED",
            f"无法解析媒体信息：{summarise_failure(text)}",
            details=[{"path": str(target)}],
        )
    return info


def extract_frame(path: str | Path, at_seconds: float, out_path: str | Path) -> Path:
    """在指定时刻抽一帧 PNG。用于收片时确认画面内容（例如 Inspector 是否可见）。"""

    source = Path(path)
    if not source.is_file():
        raise PlatformError("MEDIA_PATH_MISSING", f"媒体文件不存在：{source}")
    if at_seconds < 0:
        raise PlatformError("INVALID_ARGUMENT", f"抽帧时刻必须非负：{at_seconds}")
    destination = Path(out_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    exe, _source = find_ffmpeg()
    try:
        proc = subprocess.run(
            [
                str(exe),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{at_seconds:.3f}",
                "-i",
                str(source),
                "-frames:v",
                "1",
                "-y",
                str(destination),
            ],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PlatformError("MEDIA_FRAME_FAILED", f"抽帧失败：{exc}") from exc
    if proc.returncode != 0 or not destination.is_file():
        raise PlatformError(
            "MEDIA_FRAME_FAILED",
            f"抽帧失败：{summarise_failure(proc.stderr or '')}",
            details=[{"path": str(source), "at": f"{at_seconds:.3f}"}],
        )
    return destination
