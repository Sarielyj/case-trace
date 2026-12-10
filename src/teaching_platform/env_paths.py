"""平台外部环境的统一位置。

为什么不放仓库里：
- tesseract 读不了非 ASCII 路径，而仓库目录名可能带中文（`D:\\project\\大挑`）；
- 二进制与语言被动辄几十 MB，既不该进 git，也不该随 `git clean` 消失。

所以所有"下载来的东西"都放在仓库之外的一个固定目录，路径全 ASCII、可整体备份：

    D:\\project\\Environment\\
        ffmpeg\\ffmpeg.exe
        tessdata\\eng.traineddata
        tessdata\\chi_sim.traineddata

用 `TEACHING_ENV_ROOT` 可以把根目录换到别处（换机器、换盘符时用）。
"""

from __future__ import annotations

import os
from pathlib import Path

#: 环境根目录的默认值。
DEFAULT_ENV_ROOT = Path(r"D:\project\Environment")

#: 环境变量：覆盖环境根目录。
ENV_ROOT_VAR = "TEACHING_ENV_ROOT"


def env_root() -> Path:
    override = os.environ.get(ENV_ROOT_VAR, "").strip()
    return Path(override) if override else DEFAULT_ENV_ROOT


def tessdata_dir() -> Path:
    """语言包目录（tesseract 的 `TESSDATA_PREFIX`）。"""

    override = os.environ.get("TEACHING_TESSDATA_DIR", "").strip()
    return Path(override) if override else env_root() / "tessdata"


def ffmpeg_dir() -> Path:
    return env_root() / "ffmpeg"


def ffmpeg_exe() -> Path:
    return ffmpeg_dir() / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")


def is_ascii(path: str | Path) -> bool:
    """tesseract 与部分 Unity 工具按系统代码页传参，非 ASCII 路径会直接失败。"""

    try:
        str(path).encode("ascii")
    except UnicodeEncodeError:
        return False
    return True
