"""C# 插件的编译检查：用 Unity 自带 Roslyn，不依赖 .NET SDK。

这条用例保护的是一个环境事实：插件里新增的动作（`unity.object.delete` 等）
必须在编译层面成立。没有它，改动只能靠"看代码"确认，而不是靠编译器确认。
找不到 Unity 安装或工程 Library 时跳过——那是环境限制，不是代码问题。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "compile_unity_plugin.py"


def _unity_available() -> bool:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        from compile_unity_plugin import find_editor  # type: ignore[import-not-found]

        find_editor()
        return True
    except (SystemExit, Exception):  # noqa: BLE001 - 找不到编辑器就跳过
        return False
    finally:
        sys.path.pop(0)


SOURCES = ROOT / "samples" / "unity-p2-action" / "Assets" / "Editor" / "TeachingPlatform"


@pytest.mark.skipif(
    not SOURCES.is_dir(), reason="发布包不含 samples/ Unity 工程，缺少被测源码"
)
@pytest.mark.skipif(not _unity_available(), reason="本机没有可用的 Unity 编辑器")
def test_plugin_sources_compile_against_unity_assemblies(tmp_path: Path) -> None:
    out = tmp_path / "TeachingPlatform.dll"

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out.is_file()
    blob = out.read_bytes()
    for action in ("unity.object.delete", "unity.hierarchy.reparent", "unity.material.set"):
        assert action.encode("utf-16-le") in blob or action.encode("utf-8") in blob
