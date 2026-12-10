from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any


def _position(value: Any) -> tuple[float, float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in value):
        return None
    result = tuple(float(item) for item in value)
    if any(not math.isfinite(item) for item in result):
        return None
    return result


def _same_position(left: Any, right: Any) -> bool:
    a = _position(left)
    b = _position(right)
    return a is not None and b is not None and all(
        math.isclose(x, y, rel_tol=0, abs_tol=1e-5) for x, y in zip(a, b)
    )


def _screen_point(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    head = value[:2]
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in head):
        return None
    point = (float(head[0]), float(head[1]))
    if any(not math.isfinite(item) for item in point):
        return None
    return point


def _same_screen_point(left: Any, right: Any) -> bool:
    a = _screen_point(left)
    b = _screen_point(right)
    return (
        a is not None
        and b is not None
        and math.isclose(a[0], b[0], rel_tol=0, abs_tol=1e-3)
        and math.isclose(a[1], b[1], rel_tol=0, abs_tol=1e-3)
    )


def _screenshot(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        return {"ref": value, "path": value, "exists": False, "size": 0, "sha256": ""}
    return None


def _screenshot_path(value: dict[str, Any] | None) -> str:
    if value is None:
        return ""
    for key in ("path", "ref"):
        item = value.get(key)
        if isinstance(item, str) and item:
            return item
    return ""


def describe_screenshot(project_root: str | Path, reference: str) -> dict[str, Any]:
    """把 Unity 返回的截图引用落成可核验的文件元数据。"""

    metadata: dict[str, Any] = {
        "ref": reference,
        "path": "",
        "exists": False,
        "size": 0,
        "sha256": "",
    }
    text = (reference or "").strip()
    if not text:
        return metadata
    path = Path(text)
    if not path.is_absolute():
        path = Path(project_root) / text
    metadata["path"] = str(path)
    if not path.is_file():
        return metadata
    payload = path.read_bytes()
    metadata["exists"] = True
    metadata["size"] = len(payload)
    metadata["sha256"] = hashlib.sha256(payload).hexdigest()
    return metadata


def verify_transform_action(
    request: dict[str, Any],
    before: dict[str, Any],
    result: dict[str, Any],
    after: dict[str, Any],
    screenshots: dict[str, Any],
) -> dict[str, Any]:
    before_position = before.get("position")
    after_position = after.get("position")
    requested_position = request.get("requested_position")
    event_received = result.get("event_received") is True
    position_changed = not _same_position(before_position, after_position)
    before_point = _screen_point(before.get("target_screen_point"))
    after_point = _screen_point(after.get("target_screen_point"))
    if before_point is None or after_point is None:
        screen_point_available = False
        screen_changed = False
    else:
        screen_point_available = True
        screen_changed = not _same_screen_point(before_point, after_point)
    before_shot = _screenshot(screenshots.get("before"))
    after_shot = _screenshot(screenshots.get("after"))
    before_sha = (before_shot or {}).get("sha256")
    after_sha = (after_shot or {}).get("sha256")

    checks = [
        {
            "name": "before_matches_request",
            "passed": request.get("target_name") == before.get("target_name")
            and _same_position(request.get("expected_before"), before_position),
            "detail": "动作目标与请求前态一致（前态取自动作前的准备状态，不是动作前即时复制）。",
        },
        {
            "name": "action_succeeded",
            "passed": result.get("success") is True and event_received,
            "detail": "Unity 返回成功回执并产生真实 Transform 变更通知。",
        },
        {
            "name": "result_matches_readback",
            "passed": request.get("target_name") == after.get("target_name")
            and _same_position(requested_position, after_position)
            and _same_position(result.get("position"), after_position),
            "detail": "动作回执、请求值和 Unity 后态读回一致。",
        },
        {
            "name": "event_without_value_change",
            "passed": not event_received or position_changed,
            "detail": "检查事件存在但实际 Transform 值没有变化。",
        },
        {
            "name": "readback_matches_screen_point",
            "passed": screen_point_available and screen_changed == position_changed,
            "detail": "读回位置的变化与目标在 Scene View 上的投影点变化一致，用于发现读回与画面不一致。",
        },
        {
            "name": "unrelated_objects_unchanged",
            "passed": before.get("others", {}) == after.get("others", {}),
            "detail": "目标以外全部场景根对象的记录状态保持不变。",
        },
        {
            "name": "changed_while_inspector_closed",
            "passed": before.get("inspector_open") is False
            and after.get("inspector_open") is False
            and position_changed,
            "detail": "Inspector 关闭期间仍通过字段读回确认状态变化。",
        },
        {
            "name": "screenshots_referenced",
            "passed": bool(_screenshot_path(before_shot)) and bool(_screenshot_path(after_shot)),
            "detail": "动作前后截图均有可定位引用。",
        },
        {
            "name": "screenshot_files_verified",
            "passed": all(
                shot is not None
                and shot.get("exists") is True
                and isinstance(shot.get("size"), int)
                and shot["size"] > 0
                and isinstance(shot.get("sha256"), str)
                and len(shot["sha256"]) == 64
                for shot in (before_shot, after_shot)
            ),
            "detail": "前后截图文件在磁盘上真实存在，并记录了大小与 SHA256。",
        },
        {
            "name": "screenshots_distinct",
            "passed": isinstance(before_sha, str)
            and isinstance(after_sha, str)
            and len(before_sha) == 64
            and len(after_sha) == 64
            and before_sha != after_sha,
            "detail": "前后截图内容不同，排除复用了同一张图。",
        },
    ]
    return {"passed": all(check["passed"] for check in checks), "checks": checks}
