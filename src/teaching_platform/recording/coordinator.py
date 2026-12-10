"""配方与录制协调，录制故障不允许继续派发 GUI 子动作。"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.errors import PlatformError
from .alignment import map_events
from .ffmpeg_recorder import CaptureTarget, FfmpegRecorder


@dataclass
class RecordingConfig:
    out_path: Path
    target: CaptureTarget
    recorder: Any = field(default_factory=FfmpegRecorder)
    startup_timeout: float = 5
    stop_timeout: float = 10
    max_seconds: float = 1800
    min_free_bytes: int = 256 * 1024**2


def _events(rows):
    events = []
    for row in rows:
        payload = row["payload"]
        common = {"sequence": row["sequence"], "clock_id": payload.get("clock_id")}
        if row["stage"] == "subaction_timing":
            for name, key in (("action_dispatch", "started_monotonic_ns"), ("action_return", "finished_monotonic_ns")):
                value = payload.get(key)
                events.append(common | {"kind": name, "start_ns": value, "end_ns": value})
        elif row["stage"] == "frame":
            events.append(common | {"kind": "capture", "start_ns": payload.get("capture_started_monotonic_ns"), "end_ns": payload.get("capture_finished_monotonic_ns")})
    return events


def run_recorded(runner, config: RecordingConfig):
    recorder = config.recorder
    store, run_id = runner.store, runner.run_id
    finished = threading.Event()
    failure, cleanup_errors = [], []
    monitor = None
    previous_guard = runner.recording_guard

    def guard():
        if failure:
            raise failure[0]
        recorder.status()
        if previous_guard:
            previous_guard()

    def watch():
        while not finished.wait(.1):
            try:
                recorder.status()
            except Exception as exc:
                failure.append(exc)
                try:
                    recorder.abort("capture_monitor_failed")
                except Exception as cleanup:
                    cleanup_errors.append(str(cleanup))
                return

    def stop_monitor():
        finished.set()
        if monitor:
            monitor.join(timeout=8)
            if monitor.is_alive():
                raise PlatformError("MEDIA_MONITOR_STUCK", "录制监视器未在时限内退出")

    try:
        handle = recorder.start(config.out_path, config.target, clock_id=store.clock_id,
                                startup_timeout=config.startup_timeout, stop_timeout=config.stop_timeout,
                                max_seconds=config.max_seconds, min_free_bytes=config.min_free_bytes)
        store.append(run_id, "recording_started", {"recording_id": handle.recording_id, "path": str(config.out_path), "clock_id": store.clock_id})
        runner.recording_guard = guard
        monitor = threading.Thread(target=watch, name="p7-recording-watch", daemon=True)
        monitor.start()
        report = runner.run()
        guard()
        stop_monitor()
        if failure:
            raise failure[0]
        result = recorder.stop()
        try:
            mapping = map_events(_events(store.list_run(run_id)), result.anchor, list(result.frame_pts_ms))
        except ValueError as exc:
            mapping = {"status": "needs_review", "reason": str(exc), "events": [], "visual_alignment_verified": False}
        mapping.update({"run_id": run_id, "recording_id": result.recording_id})
        mapping_path = Path(str(result.path) + ".alignment.json")
        with mapping_path.open("x", encoding="utf-8") as output:
            json.dump(mapping, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
        # 区间定位通过不等于视觉同步实测通过，保留独立视觉校准闸门。
        recipe_passed = report.get("status") == "passed"
        publishable = bool(result.media_valid and recipe_passed and mapping["status"] == "passed" and mapping.get("visual_alignment_verified"))
        report["teaching_publishable"] = publishable
        report["teaching_status"] = "failed" if not recipe_passed else "passed" if publishable else "needs_review"
        report["recording"] = {"recording_id": result.recording_id, "media_valid": result.media_valid,
                               "path": str(result.path), "alignment_path": str(mapping_path),
                               "alignment_status": mapping["status"], "visual_alignment_verified": mapping.get("visual_alignment_verified", False),
                               "stop_dispatch_ms": result.stop_dispatch_ms, "finalize_ms": result.finalize_ms}
        store.append(run_id, "recording_report", report)
        return report
    except BaseException as exc:
        try:
            stop_monitor()
        except Exception as cleanup:
            cleanup_errors.append(str(cleanup))
        try:
            recorder.abort("recipe_or_recording_failed")
        except Exception as cleanup:
            cleanup_errors.append(str(cleanup))
        try:
            store.append(run_id, "recording_failure", {"error": str(exc), "code": getattr(exc, "code", type(exc).__name__),
                         "teaching_publishable": False, "cleanup_errors": cleanup_errors})
        except Exception as cleanup:
            exc.add_note(f"录制失败证据写入失败：{cleanup}")
        raise
    finally:
        runner.recording_guard = previous_guard
