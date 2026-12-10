"""媒体工具出口：ffmpeg 定位、媒体探针、抽帧。

平台不把 ffmpeg 装进系统 PATH，也不依赖 ffprobe：所有媒体元数据都从
`ffmpeg -i` 的 stderr 解析。这样一台干净机器上只需要一个 exe。
"""

from .ffmpeg_tool import (
    FFMPEG_ENV,
    FFMPEG_RELATIVE_DIR,
    MediaInfo,
    extract_frame,
    find_ffmpeg,
    media_tool_info,
    probe_media,
    summarise_failure,
)

__all__ = [
    "FFMPEG_ENV",
    "FFMPEG_RELATIVE_DIR",
    "MediaInfo",
    "extract_frame",
    "find_ffmpeg",
    "media_tool_info",
    "probe_media",
    "summarise_failure",
]
