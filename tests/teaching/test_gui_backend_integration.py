"""真实 GUI 后端的集成测试：开一个真窗口，截图 + OCR 读回。

默认跳过——它需要一台有桌面会话的 Windows 机器，还会在屏幕上短暂弹出一个窗口。
需要跑的时候显式打开：

    TEACHING_GUI_SMOKE=1 ./.venv/Scripts/python.exe -m pytest -q tests/teaching/test_gui_backend_integration.py

它验证的是"看得见"这条链路：找窗 → 抢前台 → 截图 → 识别 → 与期望值比对，
失败时按现场报错（缺引擎、缺语言包、读错区域），不静默通过。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "gui_backend_smoke.py"

pytestmark = pytest.mark.skipif(
    os.environ.get("TEACHING_GUI_SMOKE") != "1",
    reason="真实桌面集成测试：设置 TEACHING_GUI_SMOKE=1 才跑",
)


def test_real_gui_backend_reads_a_real_window() -> None:
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(ROOT),
    )

    assert completed.returncode == 0, f"stdout={completed.stdout}\nstderr={completed.stderr}"
    payload = completed.stdout[completed.stdout.index("{") :]
    report = json.loads(payload)

    assert report["ok"] is True
    assert report["recognizer_available"] is True
    results = {item["step_id"]: item for item in report["results"]}
    assert results["smoke-name"]["read_back"]["raw"].strip() == "RecipeCube"
    assert results["smoke-position"]["read_back"]["match"] is True
    assert Path(report["window_screenshot"]).exists()
