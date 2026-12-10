"""帧窗口证据（P6 ③/④）：每个子动作前后各截一帧，按固定规则判五项可见性。

为什么需要这一层——`step_diff` 只证明"场景状态变了"，证明不了"变化是界面操作
引起的"。帧窗口把"这一步在界面上做了什么、看到了什么"落成两样可复核的输入：

1. **画面**：每个子动作 before／after 各一张 PNG（菜单类子动作另加"菜单已展开"
   的 probe 帧），以 ``frame`` 证据行入库；证据序号就是证据库里的行号，落在本步
   ``evidence_range`` 之内才承认它属于这一步；
2. **判定**：只读三样东西——前后帧的像素差、执行器事件流、``read_back`` 的
   截图＋识别诊断。规则写成常量与纯函数，同一份输入永远得出同一个结论，测试用
   合成图片即可复现，不需要"看着像"。

五项规则（阈值单位都是"变化像素数 / 被测像素数"）：

- ``entry``：菜单类子动作（click_menu／open_menu／open_panel）的 before 帧，与
  "菜单已展开"帧（优先 click_menu 的 probe 帧，其次 after 帧）在 ``menu_fields``
  矩形并集内变化 ≥ :data:`ENTRY_MIN_CHANGE`；
- ``target``：``select_object``（创建类动作退回 ``click_menu``）的 before／after
  帧在标定档 ``name`` 矩形内变化 ≥ :data:`TARGET_MIN_CHANGE`；几乎不变时，允许用
  同一步 ``read_back`` 的截图＋识别文本包含目标名作补证；
- ``interaction``：执行器事件流里出现 click／key／type／press／hotkey，且任一
  写入类子动作 before／after 整幅画面变化 ≥ :data:`INTERACTION_MIN_CHANGE`；
- ``commit``：``submit`` 子动作成功，且它的 before／after 帧在编辑字段矩形内
  变化 ≥ :data:`COMMIT_MIN_CHANGE`；保存这类"点菜单项即提交"的动作没有
  ``submit``，退回用 ``click_menu`` 的前后帧，在**最后点击的那一项**的标定矩形内
  按同一阈值判（见 :func:`_judge_commit_via_menu`）——菜单项点下去就是提交，
  比标"不适用"更诚实；
- ``readability``：``read_back`` 用 ``screenshot+ocr`` 通道读到非空文本、没有和
  期望值冲突，且该字段矩形在 read_back 的 after 帧里非空白（墨迹比 ≥
  :data:`READABILITY_MIN_INK`）。

拿不到必需输入时返回 ``observed=None``（not_evaluated）并写明缺什么——宁可留空
也不猜；观察到"应该发生却没发生"时返回 ``observed=False``，理由同样写清。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from .gui_executor import _field_name, _menu_fields

#: 帧证据的 stage 名，和 ``evidence/store.py`` 的白名单、``timeline.py`` 的
#: STAGE_META 保持一致。
FRAME_STAGE = "frame"

#: 灰度差超过这个值才算"这个像素变了"，滤掉截图抖动与抗锯齿噪声。
PIXEL_TOLERANCE = 8

# 五项各自的阈值。宁可偏严：留空（not_evaluated）比放过没发生的事更诚实。
ENTRY_MIN_CHANGE = 0.01
TARGET_MIN_CHANGE = 0.01
COMMIT_MIN_CHANGE = 0.005
INTERACTION_MIN_CHANGE = 0.0002
READABILITY_MIN_INK = 0.002

#: 算"真实交互"的事件类型；读回、等待、找窗口这类事件不算。
INTERACTION_EVENT_KINDS = frozenset({"click", "key", "type", "press", "hotkey"})

#: 会打开菜单／面板的子动作。
MENU_SUBACTIONS = ("click_menu", "open_menu", "open_panel")
#: 会产生输入的写子动作（按顺序挑第一个有前后帧的）。
WRITE_SUBACTIONS = ("click_menu", "open_menu", "open_panel", "select_object", "input_value", "submit")

#: 新建对象类动作没有"选中既有对象"的子动作，退回用菜单点击帧看 Inspector。
CREATE_ACTIONS = frozenset({"unity.object.create_primitive"})

RULE_ENTRY = f"菜单类子动作 before 帧 vs 菜单展开帧，menu_fields 矩形并集内变化 >= {ENTRY_MIN_CHANGE:.0%}"
RULE_TARGET = f"选中/创建子动作 before/after 帧，name 矩形内变化 >= {TARGET_MIN_CHANGE:.0%}（不足时用 read_back 文本补证）"
RULE_INTERACTION = f"事件流含点击/键入，且写入类子动作整幅画面变化 >= {INTERACTION_MIN_CHANGE:.2%}"
RULE_COMMIT = f"submit 成功且 before/after 帧在编辑字段矩形内变化 >= {COMMIT_MIN_CHANGE:.1%}"
RULE_COMMIT_FALLBACK = (
    f"无 submit 时退回 click_menu：最后点击项标定矩形内 before/after 帧变化 >= {COMMIT_MIN_CHANGE:.1%}"
)
RULE_COMMIT_VIA_READ_BACK = "回车前后字段几乎不重绘时，用 read_back 截图+识别匹配到的提交值补证"
RULE_READABILITY = f"read_back 走截图+识别读到非空文本，且字段矩形墨迹比 >= {READABILITY_MIN_INK:.1%}"


@dataclass(frozen=True)
class FrameRegion:
    """窗口内相对坐标的一块矩形；和 ``FieldRegion`` 同坐标口径，但只用于裁图。"""

    x: int
    y: int
    w: int
    h: int

    def as_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}

    def box(self, width: int, height: int) -> tuple[int, int, int, int] | None:
        """裁到画面范围内的 (left, top, right, bottom)；完全越界返回 None。"""

        left = max(0, min(int(self.x), int(width)))
        top = max(0, min(int(self.y), int(height)))
        right = max(0, min(int(self.x) + int(self.w), int(width)))
        bottom = max(0, min(int(self.y) + int(self.h), int(height)))
        if right <= left or bottom <= top:
            return None
        return (left, top, right, bottom)


def union_regions(regions: Iterable[FrameRegion | None]) -> FrameRegion | None:
    """把多块矩形合成一块外包矩形；一块都没有就返回 None。"""

    boxes = [region for region in regions if region is not None]
    if not boxes:
        return None
    left = min(box.x for box in boxes)
    top = min(box.y for box in boxes)
    right = max(box.x + box.w for box in boxes)
    bottom = max(box.y + box.h for box in boxes)
    if right <= left or bottom <= top:
        return None
    return FrameRegion(left, top, right - left, bottom - top)


@dataclass(frozen=True)
class FrameShot:
    """一帧画面：顺序号是本步帧窗口内的序号（0 起），sequence 是证据库行号。"""

    step_id: str
    subaction: str
    phase: str
    index: int
    sequence: int
    path: str
    detail: str = ""
    captured_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "subaction": self.subaction,
            "phase": self.phase,
            "index": self.index,
            "sequence": self.sequence,
            "path": self.path,
            "detail": self.detail,
            "captured_at": self.captured_at,
        }


def _captured_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class FrameWindow:
    """一步的帧窗口：采集前后帧、按子动作配对，并攒出这一层的判定输入。

    `store` 只用来把每帧写成 ``frame`` 证据行；`capture` 是可注入的采集器，签名
    ``(step_id, subaction, phase, detail) -> 工程内相对路径 | None``。采集器返回
    None（没有窗口、截图失败）时不写证据行——不拿空路径冒充"拍到了"。
    """

    def __init__(
        self,
        store: Any,
        *,
        action_id: str,
        step_id: str,
        capture: Callable[[str, str, str, str], str | None] | None = None,
    ) -> None:
        self.store = store
        self.action_id = action_id
        self.step_id = step_id
        self._capture = capture
        self._shots: list[FrameShot] = []
        self._outcomes: dict[str, Mapping[str, Any]] = {}
        self._events: list[Mapping[str, Any]] = []
        self._event_sequences: list[int] = []
        self._capture_error = ""

    # -- 采集 ---------------------------------------------------------------

    def shot(self, subaction: str, phase: str, *, detail: str = "") -> FrameShot | None:
        if self._capture is None:
            return None
        capture_started_ns = time.monotonic_ns()
        try:
            path = self._capture(self.step_id, subaction, phase, detail)
            capture_finished_ns = time.monotonic_ns()
        except Exception as exc:  # noqa: BLE001 - 采集失败不能改变动作结果，只记原因
            self._capture_error = f"{type(exc).__name__}: {exc}"
            return None
        if not path:
            return None
        index = len(self._shots)
        payload = {
            "step_id": self.step_id,
            "subaction": subaction,
            "phase": phase,
            "detail": detail,
            "index": index,
            "path": str(path),
            # timeline 按 `ref` 找画面，顺手给同名字段，免得两处口径分裂。
            "ref": str(path),
            "captured_at": _captured_at(),
            "capture_started_monotonic_ns": capture_started_ns,
            "capture_finished_monotonic_ns": capture_finished_ns,
            "clock_id": getattr(self.store, "clock_id", None),
        }
        sequence = int(self.store.append(self.action_id, FRAME_STAGE, payload)) if self.store is not None else 0
        shot = FrameShot(
            step_id=self.step_id,
            subaction=subaction,
            phase=phase,
            index=index,
            sequence=sequence,
            path=str(path),
            detail=detail,
            captured_at=str(payload["captured_at"]),
        )
        self._shots.append(shot)
        return shot

    def begin_subaction(self, subaction: str) -> FrameShot | None:
        return self.shot(subaction, "before")

    def end_subaction(self, subaction: str, outcome: Mapping[str, Any] | None = None) -> FrameShot | None:
        shot = self.shot(subaction, "after")
        if outcome is not None:
            self._outcomes[subaction] = outcome
        return shot

    def record_outcome(self, subaction: str, outcome: Mapping[str, Any] | None) -> None:
        if outcome is not None:
            self._outcomes[subaction] = outcome

    def record_events(self, sequence: int, events: Sequence[Mapping[str, Any]]) -> None:
        self._events.extend(events)
        if sequence:
            self._event_sequences.append(int(sequence))

    # -- 查询 ---------------------------------------------------------------

    def pair(self, subaction: str) -> tuple[FrameShot, FrameShot] | None:
        """某个子动作的 (before, after)；缺一半或顺序倒置都算没有成对画面。"""

        before: FrameShot | None = None
        after: FrameShot | None = None
        for shot in self._shots:
            if shot.subaction != subaction:
                continue
            if shot.phase == "before" and before is None:
                before = shot
            elif shot.phase == "after":
                after = shot
        if before is None or after is None:
            return None
        if after.index <= before.index:
            return None
        return (before, after)

    def first_pair(self, subactions: Sequence[str]) -> tuple[str, tuple[FrameShot, FrameShot]] | None:
        for name in subactions:
            pair = self.pair(name)
            if pair is not None:
                return name, pair
        return None

    def probe(self) -> FrameShot | None:
        """菜单类子动作里"刚点完一个矩形"的帧（菜单展开态）。"""

        for shot in self._shots:
            if shot.phase == "probe":
                return shot
        return None

    def outcome(self, subaction: str) -> Mapping[str, Any] | None:
        return self._outcomes.get(subaction)

    def read_back_diagnostic(self) -> Mapping[str, Any] | None:
        outcome = self._outcomes.get("read_back")
        if not isinstance(outcome, Mapping):
            return None
        diagnostic = outcome.get("read_back")
        return diagnostic if isinstance(diagnostic, Mapping) else None

    def shots(self) -> list[FrameShot]:
        return list(self._shots)

    def frame_sequences(self) -> list[int]:
        return [shot.sequence for shot in self._shots if shot.sequence]

    def frames(self) -> list[dict[str, Any]]:
        return [shot.as_dict() for shot in self._shots]

    @property
    def events(self) -> list[Mapping[str, Any]]:
        return list(self._events)

    @property
    def event_sequences(self) -> list[int]:
        return list(self._event_sequences)

    @property
    def capture_error(self) -> str:
        return self._capture_error

    def missing_reason(self) -> str:
        if self._capture is None:
            return "本步没有接入画面采集器（capture），只有状态差分，没有帧窗口证据"
        if self._capture_error:
            return f"画面采集失败：{self._capture_error}"
        if not self._shots:
            return "本步没有采到任何画面，帧窗口证据为空"
        return ""


# ---------------------------------------------------------------------------
# 像素判定（纯函数，可单测）
# ---------------------------------------------------------------------------


def _open_gray(path: str) -> Any:
    """惰性导入 PIL：核心安装（无 gui extra）里不 import 图像库。"""

    from PIL import Image  # noqa: PLC0415 - 可选依赖

    return Image.open(path).convert("L")


def change_ratio(
    before: Any,
    after: Any,
    region: FrameRegion | None = None,
) -> float | None:
    """两张灰度图（或路径）在 region 内变化像素的占比；读不出来返回 None。"""

    from PIL import Image, ImageChops  # noqa: PLC0415 - 可选依赖

    try:
        old = before if hasattr(before, "crop") else Image.open(str(before)).convert("L")
        new = after if hasattr(after, "crop") else Image.open(str(after)).convert("L")
    except Exception:  # noqa: BLE001 - 缺文件/坏图一律当作"没法判"
        return None
    if old.size != new.size:
        width = min(old.size[0], new.size[0])
        height = min(old.size[1], new.size[1])
        if width <= 0 or height <= 0:
            return None
        old = old.crop((0, 0, width, height))
        new = new.crop((0, 0, width, height))
    width, height = old.size
    box = None if region is None else region.box(width, height)
    if region is not None and box is None:
        return None
    if box is not None:
        old = old.crop(box)
        new = new.crop(box)
    total = old.size[0] * old.size[1]
    if total <= 0:
        return None
    histogram = ImageChops.difference(old, new).histogram()
    changed = sum(histogram[PIXEL_TOLERANCE + 1 :])
    return changed / total


def region_change_ratio(before: Any, after: Any, region: FrameRegion | None = None) -> float | None:
    path_before = getattr(before, "path", before)
    path_after = getattr(after, "path", after)
    return change_ratio(path_before, path_after, region)


def image_ink_ratio(image: Any, region: FrameRegion | None = None) -> float | None:
    """区域里"偏离主色调"的像素占比：0 是纯色（空白/遮住），文字/控件会明显大于 0。"""

    try:
        if not hasattr(image, "crop"):
            from PIL import Image  # noqa: PLC0415 - 可选依赖

            image = Image.open(str(image)).convert("L")
        else:
            image = image.convert("L")
    except Exception:  # noqa: BLE001 - 读不出来就不判
        return None
    width, height = image.size
    box = None if region is None else region.box(width, height)
    if region is not None and box is None:
        return None
    if box is not None:
        image = image.crop(box)
    total = image.size[0] * image.size[1]
    if total <= 0:
        return None
    histogram = image.histogram()
    cumulative = 0
    median = 0
    half = total / 2
    for value, count in enumerate(histogram):
        cumulative += count
        if cumulative >= half:
            median = value
            break
    ink = sum(count for value, count in enumerate(histogram) if abs(value - median) > PIXEL_TOLERANCE)
    return ink / total


def region_ink_ratio(path: Any, region: FrameRegion | None = None) -> float | None:
    return image_ink_ratio(getattr(path, "path", path), region)


# ---------------------------------------------------------------------------
# 五项判定
# ---------------------------------------------------------------------------


def _verdict(
    observed: bool | None,
    *,
    reason: str = "",
    detail: str = "",
    evidence: Sequence[int] = (),
    rule: str = "",
    manual_review: bool = False,
) -> dict[str, Any]:
    return {
        "observed": observed,
        "reason": reason,
        "detail": detail,
        "evidence": [int(value) for value in evidence if isinstance(value, int) and value],
        "rule": rule,
        "manual_review": bool(manual_review),
    }


def _probe_region(calibration: Any, name: str) -> FrameRegion | None:
    region = calibration.field_region(name) if calibration is not None else None
    if region is None:
        return None
    return FrameRegion(int(region.x), int(region.y), int(region.w), int(region.h))


def _menu_probe_region(step: Mapping[str, Any], calibration: Any) -> FrameRegion | None:
    return union_regions(_probe_region(calibration, name) for name in _menu_fields(step))


def _edit_probe_region(step: Mapping[str, Any], calibration: Any) -> FrameRegion | None:
    region = _probe_region(calibration, _field_name(step))
    if region is not None:
        return region
    return _probe_region(calibration, "name")


def _target_name(step: Mapping[str, Any]) -> str:
    parameters = step.get("parameters") if isinstance(step.get("parameters"), Mapping) else {}
    for key in ("name", "primitive", "component_type"):
        value = parameters.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    target = step.get("target")
    return target.strip() if isinstance(target, str) else ""


def _judge_entry(step: Mapping[str, Any], calibration: Any, window: FrameWindow) -> dict[str, Any]:
    found = window.first_pair(MENU_SUBACTIONS)
    if found is None:
        return _verdict(
            None,
            reason="该步没有菜单/面板入口子动作（click_menu/open_menu/open_panel）的成对画面，入口项无从判定",
            rule=RULE_ENTRY,
            manual_review=True,
        )
    subaction, pair = found
    expanded = window.probe() or pair[1]
    region = _menu_probe_region(step, calibration)
    if region is None:
        return _verdict(
            None,
            reason="标定档里没有本步 menu_fields 的矩形，入口画面无法定位到菜单区域",
            rule=RULE_ENTRY,
            manual_review=True,
        )
    ratio = region_change_ratio(pair[0], expanded, region)
    evidence = [pair[0].sequence, expanded.sequence]
    if ratio is None:
        return _verdict(None, reason="入口前后画面读不出来（文件缺失或损坏）", evidence=evidence, rule=RULE_ENTRY)
    if ratio >= ENTRY_MIN_CHANGE:
        phase = "菜单展开帧" if expanded.phase == "probe" else "after 帧"
        return _verdict(
            True,
            detail=f"{subaction}: {phase}在菜单区域变化 {ratio:.2%}（阈值 {ENTRY_MIN_CHANGE:.0%}）",
            evidence=evidence,
            rule=RULE_ENTRY,
        )
    return _verdict(
        False,
        reason=f"{subaction} 前后菜单区域只变了 {ratio:.2%}，低于阈值 {ENTRY_MIN_CHANGE:.0%}；入口没有打开或画面没有刷新",
        evidence=evidence,
        rule=RULE_ENTRY,
    )


def _judge_target(step: Mapping[str, Any], calibration: Any, window: FrameWindow) -> dict[str, Any]:
    action = str(step.get("action") or "")
    subactions = ("select_object", "click_menu") if action in CREATE_ACTIONS else ("select_object",)
    found = window.first_pair(subactions)
    if found is None:
        return _verdict(
            None,
            reason="该步没有选中/创建目标的子动作（select_object）的成对画面，目标项无从判定",
            rule=RULE_TARGET,
            manual_review=True,
        )
    subaction, pair = found
    region = _probe_region(calibration, "name")
    if region is None:
        return _verdict(
            None,
            reason="标定档里没有 name（Inspector 名称框）矩形，选中态画面无法定位",
            rule=RULE_TARGET,
            manual_review=True,
        )
    ratio = region_change_ratio(pair[0], pair[1], region)
    evidence = [pair[0].sequence, pair[1].sequence]
    if ratio is None:
        return _verdict(None, reason="目标前后画面读不出来（文件缺失或损坏）", evidence=evidence, rule=RULE_TARGET)
    if ratio >= TARGET_MIN_CHANGE:
        return _verdict(
            True,
            detail=f"{subaction}: 名称框区域变化 {ratio:.2%}（阈值 {TARGET_MIN_CHANGE:.0%}）",
            evidence=evidence,
            rule=RULE_TARGET,
        )
    # 名称框几乎没变，可能是"对象本来就处于选中态"。这时允许 read_back 的
    # 截图+识别文本作补证：读到的名字就是本步目标名，说明目标确实在界面上。
    expected = _target_name(step)
    diagnostic = window.read_back_diagnostic()
    if expected and diagnostic is not None:
        channel = str(diagnostic.get("channel") or "")
        text = str(diagnostic.get("normalised") or diagnostic.get("raw") or "").strip()
        if channel == "screenshot+ocr" and text and expected.lower() in text.lower():
            read_back_pair = window.pair("read_back")
            if read_back_pair is not None:
                evidence.append(read_back_pair[1].sequence)
            return _verdict(
                True,
                detail=(
                    f"{subaction}: 名称框像素只变了 {ratio:.2%}（对象可能已选中），"
                    f"但 read_back 截图+识别读到目标名「{text}」"
                ),
                evidence=evidence,
                rule=RULE_TARGET,
            )
    return _verdict(
        False,
        reason=(
            f"{subaction} 前后名称框只变了 {ratio:.2%}，低于阈值 {TARGET_MIN_CHANGE:.0%}，"
            f"也没有 read_back 读到目标名「{expected or '未声明'}」作补证"
        ),
        evidence=evidence,
        rule=RULE_TARGET,
    )


def _judge_interaction(step: Mapping[str, Any], calibration: Any, window: FrameWindow) -> dict[str, Any]:
    kinds = sorted(
        {
            str(event.get("kind") or "")
            for event in window.events
            if isinstance(event, Mapping) and str(event.get("kind") or "") in INTERACTION_EVENT_KINDS
        }
    )
    if not kinds:
        return _verdict(
            False,
            reason="执行器事件流里没有点击/键入/按键事件；后台改值不算界面交互",
            rule=RULE_INTERACTION,
        )
    best: tuple[float, str, tuple[FrameShot, FrameShot]] | None = None
    for name in WRITE_SUBACTIONS:
        pair = window.pair(name)
        if pair is None:
            continue
        ratio = region_change_ratio(pair[0], pair[1])
        if ratio is not None and (best is None or ratio > best[0]):
            best = (ratio, name, pair)
        if name not in MENU_SUBACTIONS:
            continue
        # 菜单"点开又点收"时 before/after 会落回同一画面（File→Save 实测净变化 0%），
        # 真正证明交互发生过的是菜单展开帧：before→probe 那一跳。
        for shot in window.shots():
            if shot.subaction != name or shot.phase != "probe":
                continue
            probe_ratio = region_change_ratio(pair[0], shot)
            if probe_ratio is not None and (best is None or probe_ratio > best[0]):
                best = (probe_ratio, f"{name}(菜单展开帧)", (pair[0], shot))
    evidence = list(window.event_sequences)
    if best is None:
        return _verdict(
            None,
            reason=f"有 {'/'.join(kinds)} 事件，但没有写入类子动作的成对画面，无法核对交互在画面上发生",
            evidence=evidence,
            rule=RULE_INTERACTION,
            manual_review=True,
        )
    ratio, name, pair = best
    evidence.extend([pair[0].sequence, pair[1].sequence])
    if ratio >= INTERACTION_MIN_CHANGE:
        return _verdict(
            True,
            detail=f"事件 {'/'.join(kinds)}；{name} 前后整幅画面变化 {ratio:.2%}（阈值 {INTERACTION_MIN_CHANGE:.2%}）",
            evidence=evidence,
            rule=RULE_INTERACTION,
        )
    return _verdict(
        False,
        reason=(
            f"事件 {'/'.join(kinds)} 有记录，但 {name} 前后整幅画面只变了 {ratio:.2%}，"
            f"低于阈值 {INTERACTION_MIN_CHANGE:.2%}；交互没有在画面上留下变化"
        ),
        evidence=evidence,
        rule=RULE_INTERACTION,
    )


def _clicked_menu_fields(outcome: Mapping[str, Any]) -> list[str]:
    """``click_menu`` 结果里"按顺序点过哪些矩形"；没有就返回空表。

    结构来自 ``GuiExecutor._click_menu``：``{"click_menu": {"fields": [...], "step_id": ...}}``。
    """

    payload = outcome.get("click_menu") if isinstance(outcome, Mapping) else None
    fields = payload.get("fields") if isinstance(payload, Mapping) else None
    if not isinstance(fields, Sequence) or isinstance(fields, (str, bytes)):
        return []
    return [str(name) for name in fields if isinstance(name, str) and name]


def _last_menu_expanded_shot(
    step: Mapping[str, Any],
    calibration: Any,
    window: FrameWindow,
    subaction: str = "click_menu",
) -> FrameShot | None:
    """``click_menu`` 里"菜单确实展开过"的最后一帧。

    菜单项点下去之后菜单会收起，``before``/``after`` 两帧可能落回同一像素
    （File→Save 实测：点开再点收，菜单区域净变化 0.00%）。真正能证明"这一项
    被点中"的画面是菜单还展开着的 probe 帧——它在菜单区域里和 before 差得足够
    多，说明菜单确实被点开了。取最后一帧：多级菜单里越靠后的展开态离"点最后
    一项"越近。
    """

    pair = window.pair(subaction)
    if pair is None:
        return None
    region = _menu_probe_region(step, calibration)
    expanded: FrameShot | None = None
    for shot in window.shots():
        if shot.subaction != subaction or shot.phase != "probe":
            continue
        if not pair[0].index < shot.index < pair[1].index:
            continue
        ratio = region_change_ratio(pair[0], shot, region)
        if ratio is not None and ratio >= ENTRY_MIN_CHANGE:
            expanded = shot
    return expanded


def _read_back_committed(window: FrameWindow) -> tuple[str, int] | None:
    """read_back 的截图+识别是否已经读到"提交后的字段值"。

    有些皮肤里回车几乎不重绘字段（真机实测：回车前后字段区只差 0.16%），光看
    回车前后两帧会把真提交判成假提交。这时用 read_back 已经读到的文本补证：
    读回发生在提交之后，界面显示的就是提交后的值。
    """

    diagnostic = window.read_back_diagnostic()
    if not isinstance(diagnostic, Mapping):
        return None
    if str(diagnostic.get("channel") or "") != "screenshot+ocr":
        return None
    if diagnostic.get("match") is not True:
        return None
    text = str(diagnostic.get("normalised") or diagnostic.get("raw") or "").strip()
    if not text:
        return None
    pair = window.pair("read_back")
    sequence = pair[1].sequence if pair is not None else 0
    return text, sequence


def _judge_commit_via_menu(
    step: Mapping[str, Any],
    calibration: Any,
    window: FrameWindow,
) -> dict[str, Any]:
    """没有 ``submit`` 时的提交判定：保存靠"点菜单项"完成，点击本身就是提交。

    诚实的口径是**按提交判**而不是标不适用：菜单项点下去、画面在那一项上变了，
    说明这次点击确实被界面接收了。证据记该子动作的前后帧序号，最后点击项的名
    字写进 detail／reason，复核时能对上标定档里的矩形。
    """

    outcome = window.outcome("click_menu")
    if outcome is None:
        return _verdict(
            None,
            reason=(
                "该步既没有 submit（回车确认）也没有 click_menu（菜单提交）子动作，"
                "提交项无从判定；保存类动作需要额外的读回证据"
            ),
            rule=RULE_COMMIT_FALLBACK,
            manual_review=True,
        )
    if not bool(outcome.get("ok", True)):
        return _verdict(
            False,
            reason=f"菜单提交子动作失败：{outcome.get('error') or outcome.get('detail') or '未知原因'}",
            rule=RULE_COMMIT_FALLBACK,
        )
    pair = window.pair("click_menu")
    if pair is None:
        return _verdict(
            None,
            reason="菜单提交子动作没有成对画面，无法核对点击菜单项后是否真的提交",
            rule=RULE_COMMIT_FALLBACK,
            manual_review=True,
        )
    fields = _clicked_menu_fields(outcome)
    if not fields:
        return _verdict(
            None,
            reason="菜单提交子动作没有记录点过哪些矩形，无法定位「被点击的最后一项」的标定矩形",
            rule=RULE_COMMIT_FALLBACK,
            manual_review=True,
        )
    last = fields[-1]
    region = _probe_region(calibration, last)
    if region is None:
        return _verdict(
            None,
            reason=f"标定档里没有最后点击项「{last}」的矩形，菜单提交画面无法定位",
            rule=RULE_COMMIT_FALLBACK,
            manual_review=True,
        )
    expanded = _last_menu_expanded_shot(step, calibration, window)
    before_shot = expanded if expanded is not None else pair[0]
    ratio = region_change_ratio(before_shot, pair[1], region)
    evidence = [before_shot.sequence, pair[1].sequence]
    if ratio is None:
        return _verdict(
            None,
            reason="菜单提交前后画面读不出来（文件缺失或损坏）",
            evidence=evidence,
            rule=RULE_COMMIT_FALLBACK,
        )
    where = "菜单展开帧→点击后帧" if expanded is not None else "前后帧"
    detail = (
        f"无 submit，退用 click_menu 提交：最后点击项「{last}」矩形内{where}变化 "
        f"{ratio:.2%}（阈值 {COMMIT_MIN_CHANGE:.1%}）"
    )
    if ratio >= COMMIT_MIN_CHANGE:
        return _verdict(True, detail=detail, evidence=evidence, rule=RULE_COMMIT_FALLBACK)
    return _verdict(
        False,
        reason=(
            f"菜单提交子动作点了 {len(fields)} 项，但最后点击项「{last}」矩形内{where}只变了 "
            f"{ratio:.2%}，低于阈值 {COMMIT_MIN_CHANGE:.1%}；这次点击没有在画面上生效"
        ),
        evidence=evidence,
        rule=RULE_COMMIT_FALLBACK,
    )


def _judge_commit(step: Mapping[str, Any], calibration: Any, window: FrameWindow) -> dict[str, Any]:
    outcome = window.outcome("submit")
    if outcome is None:
        return _judge_commit_via_menu(step, calibration, window)
    if not bool(outcome.get("ok", True)):
        return _verdict(
            False,
            reason=f"提交子动作失败：{outcome.get('error') or outcome.get('detail') or '未知原因'}",
            rule=RULE_COMMIT,
        )
    pair = window.pair("submit")
    if pair is None:
        return _verdict(
            None,
            reason="提交子动作没有成对画面，无法核对回车后字段是否真的提交",
            rule=RULE_COMMIT,
            manual_review=True,
        )
    region = _edit_probe_region(step, calibration)
    if region is None:
        return _verdict(
            None,
            reason="标定档里没有本步编辑字段矩形，提交画面无法定位",
            rule=RULE_COMMIT,
            manual_review=True,
        )
    ratio = region_change_ratio(pair[0], pair[1], region)
    evidence = [pair[0].sequence, pair[1].sequence]
    if ratio is None:
        return _verdict(None, reason="提交前后画面读不出来（文件缺失或损坏）", evidence=evidence, rule=RULE_COMMIT)
    if ratio >= COMMIT_MIN_CHANGE:
        return _verdict(
            True,
            detail=f"回车后字段区域变化 {ratio:.2%}（阈值 {COMMIT_MIN_CHANGE:.1%}）",
            evidence=evidence,
            rule=RULE_COMMIT,
        )
    committed = _read_back_committed(window)
    if committed is not None:
        text, read_sequence = committed
        if read_sequence:
            evidence.append(read_sequence)
        return _verdict(
            True,
            detail=(
                f"回车帧内字段只变了 {ratio:.2%}（低于阈值 {COMMIT_MIN_CHANGE:.1%}），"
                f"但 read_back 截图+识别读到提交后的值「{text}」，按已提交记"
            ),
            evidence=evidence,
            rule=RULE_COMMIT_VIA_READ_BACK,
        )
    return _verdict(
        False,
        reason=(
            f"回车后字段区域只变了 {ratio:.2%}，低于阈值 {COMMIT_MIN_CHANGE:.1%}；"
            f"也没有 read_back 读到提交后的值作补证，提交没有在画面上生效"
        ),
        evidence=evidence,
        rule=RULE_COMMIT,
    )


def _judge_readability(step: Mapping[str, Any], calibration: Any, window: FrameWindow) -> dict[str, Any]:
    outcome = window.outcome("read_back")
    if outcome is None:
        return _verdict(
            None,
            reason="该步没有 read_back（读回）子动作，可读项无从判定",
            rule=RULE_READABILITY,
            manual_review=True,
        )
    pair = window.pair("read_back")
    evidence = [pair[1].sequence] if pair is not None else []
    diagnostic = window.read_back_diagnostic()
    if diagnostic is None:
        return _verdict(
            False,
            reason="读回没有留下截图+识别诊断，无法证明界面可读",
            evidence=evidence,
            rule=RULE_READABILITY,
        )
    channel = str(diagnostic.get("channel") or "")
    if channel != "screenshot+ocr":
        return _verdict(
            None,
            reason=f"读回通道是 {channel or '未知'}，不是截图+识别；不能当作画面可读",
            evidence=evidence,
            rule=RULE_READABILITY,
            manual_review=True,
        )
    raw = str(diagnostic.get("raw") or "").strip()
    if not raw:
        return _verdict(False, reason="截图+识别没有读到任何文本，界面不可读", evidence=evidence, rule=RULE_READABILITY)
    if diagnostic.get("match") is False:
        return _verdict(
            False,
            reason=f"截图+识别读到「{raw}」，但与期望值不一致",
            evidence=evidence,
            rule=RULE_READABILITY,
        )
    region = _edit_probe_region(step, calibration)
    if region is not None and pair is not None:
        ink = region_ink_ratio(pair[1], region)
        if ink is not None and ink < READABILITY_MIN_INK:
            return _verdict(
                False,
                reason=f"读回区域在画面上是空白（墨迹比 {ink:.2%} < {READABILITY_MIN_INK:.1%}），与识别文本矛盾",
                evidence=evidence,
                rule=RULE_READABILITY,
            )
    detail = f"截图+识别读到「{raw}」"
    if diagnostic.get("match") is True:
        detail += "，与期望一致"
    return _verdict(True, detail=detail, evidence=evidence, rule=RULE_READABILITY)


_JUDGES: dict[str, Callable[[Mapping[str, Any], Any, FrameWindow], dict[str, Any]]] = {
    "entry": _judge_entry,
    "target": _judge_target,
    "interaction": _judge_interaction,
    "commit": _judge_commit,
    "readability": _judge_readability,
}


def judge(
    item: str,
    *,
    step: Mapping[str, Any],
    calibration: Any,
    window: FrameWindow | None,
) -> dict[str, Any]:
    """对一步的某一项可见性给出 observed/理由/证据序号；没有帧窗口时不猜。"""

    handler = _JUDGES.get(item)
    if handler is None:
        return _verdict(None, reason=f"没有为「{item}」定义帧窗口判定规则", manual_review=True)
    if window is None:
        return _verdict(None, reason="本步没有帧窗口（采集器未接入），该项无从判定", manual_review=True)
    missing = window.missing_reason()
    if missing:
        return _verdict(None, reason=missing, manual_review=True)
    return handler(step, calibration, window)
