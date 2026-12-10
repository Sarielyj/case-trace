"""按实际容器 PTS 定位事件；区间宽度描述不确定度，不等同于视觉误差。"""

from bisect import bisect_left
from math import isfinite
from typing import Any


def map_events(
    events: list[dict[str, Any]], anchor: dict[str, Any], pts_ms: list[float],
    *, threshold_ms: float = 100,
) -> dict[str, Any]:
    if not pts_ms or any(not isfinite(p) for p in pts_ms) or any(b <= a for a, b in zip(pts_ms, pts_ms[1:])):
        raise ValueError("容器 PTS 为空、非有限、重复或顺序倒退")
    low, high = anchor.get("first_frame_low_ns"), anchor.get("first_frame_high_ns")
    if not isinstance(low, int) or not isinstance(high, int) or high < low or not anchor.get("clock_id"):
        raise ValueError("缺少首帧保守锚点区间或时钟标识")
    mapped = []
    for event in events:
        row = {"sequence": event.get("sequence"), "kind": event.get("kind"), "pts_ms": None, "uncertainty_ms": None, "reasons": []}
        start, end = event.get("start_ns"), event.get("end_ns")
        if not isinstance(start, int) or not isinstance(end, int) or end < start:
            row["reasons"].append("event_time_missing")
        elif event.get("clock_id") != anchor["clock_id"]:
            row["reasons"].append("clock_mismatch")
        else:
            earliest = pts_ms[0] + (start - high) / 1_000_000
            latest = pts_ms[0] + (end - low) / 1_000_000
            estimate = (earliest + latest) / 2
            index = bisect_left(pts_ms, estimate)
            if index >= len(pts_ms) or estimate < pts_ms[0]:
                row["reasons"].append("outside_media")
            else:
                selected = pts_ms[index]
                row["pts_ms"] = selected
                row["uncertainty_ms"] = max(abs(selected - earliest), abs(selected - latest))
                if earliest < pts_ms[0] or latest > pts_ms[-1]:
                    row["reasons"].append("outside_media")
                if row["uncertainty_ms"] > threshold_ms:
                    row["reasons"].append("uncertainty_exceeded")
        mapped.append(row)
    return {"status": "passed" if mapped and all(not row["reasons"] for row in mapped) else "needs_review",
            "method": "conservative_first_frame_interval", "threshold_ms": threshold_ms,
            "visual_alignment_verified": False, "anchor": anchor, "events": mapped}
