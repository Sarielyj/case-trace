"""Timestamp Unity project file metadata until interrupted; never reads file contents."""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from run_unity_recipe import UnityProjectFileMonitor  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="只读监控 Unity 项目文件变更并记录时间戳。")
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--interval", type=float, default=0.5)
    args = parser.parse_args()

    clock_id = uuid.uuid4().hex
    monitor = UnityProjectFileMonitor(Path(args.project_root).resolve(), clock_id=clock_id, interval_seconds=args.interval)
    started_at = datetime.now(timezone.utc).isoformat()
    monitor.start()
    print(json.dumps({"status": "monitoring", "project_root": str(Path(args.project_root).resolve()), "clock_id": clock_id}, ensure_ascii=False), flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        summary = monitor.stop()
    out = Path(args.out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "unity-readonly-file-monitor/v1",
        "project_root": str(Path(args.project_root).resolve()),
        "started_at_utc": started_at,
        "ended_at_utc": datetime.now(timezone.utc).isoformat(),
        "clock_id": clock_id,
        "summary": summary,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": summary.get("status"), "events": len(summary.get("events") or []), "out": str(out)}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
