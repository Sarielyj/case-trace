"""从显式绑定的本地配置启动 Unity GUI 配方。"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from ..core.errors import PlatformError


def run_bound_recipe(root: Path, config_path: Path, recipe: dict, *, run_id: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise PlatformError("INVALID_ARGUMENT", "运行编号包含不支持的字符。")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        project = Path(config["project_root"]).resolve(strict=True)
        calibration = Path(config["calibration"]).resolve(strict=True)
        if not (project / "Assets").is_dir() or not calibration.is_file():
            raise ValueError("需要 Unity 工程和有效标定文件")
        instance = config["instance"]
        window = config["window_title"]
        if not isinstance(instance, str) or not instance or not isinstance(window, str) or not window:
            raise ValueError("需要显式 Unity 实例名和窗口标题")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PlatformError("NOT_READY", f"Unity GUI 配置无效：{exc}") from exc

    output = config_path.parent / "gui-runs" / run_id
    try:
        output.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise PlatformError("NOT_READY", "运行目录无法创建或已使用。") from exc
    entry = ["--gui-runner"] if getattr(sys, "frozen", False) else [str(root / "scripts/run_unity_recipe.py")]
    try:
        result = subprocess.run(
            [
                sys.executable, *entry, "--root", str(root), "--recipe-id", recipe["recipe_id"],
                "--run-id", run_id, "--calibration", str(calibration), "--window-title", window,
                "--unity-instance", instance, "--expected-project-root", str(project),
                "--out", str(output), "--database", str(output / "evidence.sqlite3"), "--verify-reopen",
            ],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            timeout=240,
        )
        (output / "runner.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        evidence = output / f"{run_id}.json"
        report = json.loads(evidence.read_text(encoding="utf-8"))["report"]
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        raise PlatformError(
            "NOT_READY", f"GUI 执行未取得完整回执，先核对场景。证据目录：{output}",
            side_effect_state="unknown", retry_policy="reconcile_first",
        ) from exc
    report["report_path"] = str(evidence)
    report.setdefault("teaching_status", None)
    report.setdefault("teaching_publishable", False)
    return report
