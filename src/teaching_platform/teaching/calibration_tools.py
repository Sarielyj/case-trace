"""标定辅助：把"框出来的矩形"变成可用的标定档，并当场核对读得到什么。

这里放的是**不依赖图形界面**的部分，因此可以单测：

- 四个整数怎么从一次拖拽里算出来（含反向拖拽、太小、越界）；
- 矩形相对窗口左上角怎么换算（窗口会动，存绝对坐标就用不了第二次）；
- 标定档怎么组装（`source="manual"`：手工框的，不是录像核对过的）；
- 框完之后怎么立刻验一遍（识别出来的字与字段类型对不对得上）。

真正让人"拖着框"的界面在 `scripts/calibrate_unity.py`，它只负责收集矩形。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from .step_runner import CalibrationProfile, FieldRegion, OcrSettings
from .gui_executor import _normalise_readback, _numbers

# 小于这个边长不可能是字段值区，多半是手抖点了一下。
MIN_RECT_PX = 6


@dataclass(frozen=True)
class FieldSpec:
    """要标定的一个字段：叫什么、界面上怎么念、读回来是什么类型。"""

    name: str
    label: str
    kind: str = "text"


# Unity Inspector 里与九个白名单动作相关的字段。顺序就是引导里的框选顺序。
DEFAULT_UNITY_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec("name", "对象名称（Inspector 顶部 Name）", "text"),
    FieldSpec("position", "位置 Position（X/Y/Z 三个数字，用于读回）", "vector"),
    FieldSpec("position.x", "位置 X 的数值框（只框数字）", "scalar"),
    FieldSpec("position.y", "位置 Y 的数值框（只框数字）", "scalar"),
    FieldSpec("position.z", "位置 Z 的数值框（只框数字）", "scalar"),
    FieldSpec("rotation_euler", "旋转 Rotation（X/Y/Z 三个数字，用于读回）", "vector"),
    FieldSpec("rotation_euler.x", "旋转 X 的数值框（只框数字）", "scalar"),
    FieldSpec("rotation_euler.y", "旋转 Y 的数值框（只框数字）", "scalar"),
    FieldSpec("rotation_euler.z", "旋转 Z 的数值框（只框数字）", "scalar"),
    FieldSpec("scale", "缩放 Scale（X/Y/Z 三个数字，用于读回）", "vector"),
    FieldSpec("scale.x", "缩放 X 的数值框（只框数字）", "scalar"),
    FieldSpec("scale.y", "缩放 Y 的数值框（只框数字）", "scalar"),
    FieldSpec("scale.z", "缩放 Z 的数值框（只框数字）", "scalar"),
    FieldSpec("component_type", "组件标题（如 Rigidbody）", "text"),
)


def normalise_rect(x1: float, y1: float, x2: float, y2: float) -> tuple[int, int, int, int]:
    """两种拖拽方向都接受，返回 (x, y, w, h)，x/y 取左上角。"""

    left, right = sorted((int(round(x1)), int(round(x2))))
    top, bottom = sorted((int(round(y1)), int(round(y2))))
    return left, top, right - left, bottom - top


def region_for_field(
    rect: tuple[int, int, int, int],
    window_origin: tuple[int, int],
    window_size: tuple[int, int],
    *,
    kind: str = "text",
    name: str = "",
) -> FieldRegion:
    """把屏幕坐标的矩形换算成"相对窗口"的字段区域，并夹到窗口内。

    越界不静默放行：夹回来之后如果仍然太小，就报错——宁可让标定失败，
    也不要存一个每次都读错地方的矩形。
    """

    x, y, w, h = rect
    if w < MIN_RECT_PX or h < MIN_RECT_PX:
        raise ValueError(f"框选太小（{w}x{h}），至少需要 {MIN_RECT_PX}px：{name or '未命名字段'}")

    origin_x, origin_y = int(window_origin[0]), int(window_origin[1])
    width, height = int(window_size[0]), int(window_size[1])

    left = max(0, x - origin_x)
    top = max(0, y - origin_y)
    right = min(width, x - origin_x + w)
    bottom = min(height, y - origin_y + h)

    clipped_w = right - left
    clipped_h = bottom - top
    if clipped_w < MIN_RECT_PX or clipped_h < MIN_RECT_PX:
        raise ValueError(
            f"框选几乎全在窗口外（窗口 {width}x{height}，框 {x},{y},{w},{h}）：{name or '未命名字段'}"
        )

    return FieldRegion(x=left, y=top, w=clipped_w, h=clipped_h, kind=kind)


def build_profile(
    window_title: str,
    regions: Mapping[str, FieldRegion],
    *,
    source: str = "manual",
    reference: str = "",
    lang: str = "chi_sim+eng",
    psm: int = 7,
    app_family: str = "unity",
    menu_open_wait_ms: int = 1500,
    inspector_refresh_wait_ms: int = 1500,
    focus_switch_strategy: str = "keyboard",
) -> CalibrationProfile:
    """组装标定档。`source="manual"` 是"手工框的"，不是"录像核对过的"。

    两者在证据里必须能分开：手工框只说明坐标是量出来的，
    不能说明等待时长与操作路径符合真实使用习惯。
    """

    if not regions:
        raise ValueError("一个字段都没框，标定档没有意义")

    return CalibrationProfile(
        menu_open_wait_ms=menu_open_wait_ms,
        inspector_refresh_wait_ms=inspector_refresh_wait_ms,
        focus_switch_strategy=focus_switch_strategy,
        source=source,
        reference=reference,
        app_family=app_family,
        window_title=window_title,
        fields=dict(regions),
        ocr=OcrSettings(engine="tesseract", lang=lang, psm=psm),
    )


def read_region(recognizer: Any, screenshot: Callable[[FieldRegion], Any], region: FieldRegion) -> str:
    """截一块 → 识别 → 返回原始文本。识别器不可用就抛错，不返回空串冒充"读到了空的"。"""

    if not getattr(recognizer, "available", False):
        raise RuntimeError(f"识别器不可用：{getattr(recognizer, 'reason', '未知原因')}")
    image = screenshot(region)
    return recognizer.read(image, region.kind)


def verify_profile(
    profile: CalibrationProfile,
    recognizer: Any,
    screenshot: Callable[[FieldRegion], Any],
) -> list[dict[str, Any]]:
    """逐字段读一遍，判断"读出来的东西能不能用"。

    判定不猜：文本字段要非空；数值字段要能按字段类型解析出数字，
    向量字段还必须凑够三个数（只有一个数说明框选只盖住了 X）。
    """

    report: list[dict[str, Any]] = []
    for name, region in profile.fields.items():
        item: dict[str, Any] = {"field": name, "kind": region.kind, "region": region.as_dict()}
        try:
            raw = read_region(recognizer, screenshot, region)
        except Exception as exc:  # noqa: BLE001 - 读不出来就是读不出来，原样带回
            item.update({"ok": False, "reason": str(exc), "raw": ""})
            report.append(item)
            continue

        item["raw"] = raw
        stripped = " ".join(raw.split())
        if region.kind in {"vector", "scalar"}:
            numbers = _numbers(raw)
            normalised = _normalise_readback(raw, region.kind)
            item["numbers"] = list(numbers)
            item["normalised"] = list(normalised) if isinstance(normalised, tuple) else normalised
            enough = len(numbers) >= (3 if region.kind == "vector" else 1)
            item["ok"] = bool(enough)
            item["reason"] = "" if enough else (
                f"只认出 {len(numbers)} 个数字，{'向量需要三个' if region.kind == 'vector' else '标量需要一个'}"
            )
        else:
            item["ok"] = bool(stripped)
            item["reason"] = "" if stripped else "区域内没有识别到文字"
        report.append(item)

    return report


def summarize_verification(report: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把逐字段结果压成一行结论，给命令行和文档用。"""

    items = list(report)
    failed = [item["field"] for item in items if not item.get("ok")]
    return {
        "fields": len(items),
        "passed": len(items) - len(failed),
        "failed": failed,
        "ok": not failed,
    }


def fields_from_specs(names: Iterable[str] | None = None) -> tuple[FieldSpec, ...]:
    """按名字挑要标定的字段；给错名字就报错并列出可选项。"""

    if not names:
        return DEFAULT_UNITY_FIELDS
    wanted = [str(name).strip() for name in names if str(name).strip()]
    known = {spec.name: spec for spec in DEFAULT_UNITY_FIELDS}
    unknown = [name for name in wanted if name not in known]
    if unknown:
        raise ValueError(f"未知字段：{unknown}；可用字段：{list(known)}")
    return tuple(known[name] for name in wanted)
