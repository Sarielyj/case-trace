"""按配方逐步执行的运行器。

这一层只负责"把一步走完、把每一步的证据落下来"，不直接操作鼠标键盘：
真正的界面动作由注入的 `interactor` 完成，界面观测由 `observer` 完成。
这样在 GUI 后端（`gui_executor`）尚未标定之前，配方、可见性判定、
通道闸门与证据格式都可以先被测试与审计。

三条硬约束：

1. 通道闸门：只有 `gui` 通道、且这一步的变更记录里没有隐藏通道，
   才可能记 `demonstration=True`；后台改值不算演示。
2. 六项可见性每项都要落证据，缺了也要落 `observed: None`，
   不能靠"没记录"冒充通过。
3. 声明 `gui` 却一条记录都没有的窗口，记 `needs_review` 而不是通过：
   证据不足与伪造是两件事。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from ..core.action_gate import ALLOWED_LOCAL_ACTIONS
from .planner import DEFAULT_STEP_ACTIONS, recipe_actions

# 平台授权的六个动作（与  同源）；
# 配方里出现  这类动作要在运行时就失败。
KNOWN_STEP_ACTIONS = frozenset(ALLOWED_LOCAL_ACTIONS)
from .provenance import (
    CHANNEL_UNKNOWN,
    CHANNEL_GUI,
    effective_channel,
    gui_only_problems,
    quiet_windows,
    summarize as summarize_provenance,
)
from .visibility import (
    GUI_CHANNEL,
    VISIBILITY_ITEMS,
    assess_visibility,
    summarize as summarize_visibility,
)

# 保守默认值。要等人工参考录像标定之后才换成实测值；
# 在换掉之前，配方保持 `verified_by=not_verified`，验收保持 `not_run`。
CALIBRATION_DEFAULTS: dict[str, Any] = {
    "menu_open_wait_ms": 1500,
    "inspector_refresh_wait_ms": 1500,
    "focus_switch_strategy": "keyboard",
}

DEMONSTRATION_CHANNEL = CHANNEL_GUI


def _platform_error(code: str, message: str, *, detail_code: str = "", field: str = "", value: str = "") -> Any:
    from ..core.errors import PlatformError

    details = []
    if detail_code:
        details.append({"code": detail_code, "field": field, "message": value or message})
    return PlatformError(
        code,
        message,
        side_effect_state="not_started",
        retry_policy="after_fix",
        details=details,
    )


FIELD_KINDS = ("text", "vector", "scalar")

# 子动作结果里这些键是"诊断证据"，必须原样进 step_summary：
# 读回失败时错误码单独一个 VERIFICATION_FAILED 说明不了任何事，得连
# 看的是哪块矩形、OCR 读出什么、期望什么、是否一致一起留下来。
SUBACTION_DIAGNOSTIC_KEYS = (
    "field",
    "region",
    "regions",
    "raw",
    "normalised",
    "expected",
    "match",
    "ocr_corrections",
    "read_back",
)


def _outcome_diagnostics(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """成功子动作里要带进摘要的诊断键。"""

    return {key: outcome[key] for key in SUBACTION_DIAGNOSTIC_KEYS if key in outcome}


def _error_diagnostics(exc: Exception) -> dict[str, Any]:
    """失败子动作里要带进摘要的诊断键（摊平 `PlatformError.details[0]`）。

    错误明细本来就带 `raw`/`expected`/`match` 这些键，但摘要只记了错误码把它们
    丢了；这里摊平复制一份，证据里就能直接指向"看出了什么"。
    """

    details = getattr(exc, "details", None) or []
    first = details[0] if details and isinstance(details[0], Mapping) else {}
    record: dict[str, Any] = {
        "error_message": str(first.get("message") or getattr(exc, "message", "") or exc)
    }
    if first:
        record["error_details"] = dict(first)
    for key in SUBACTION_DIAGNOSTIC_KEYS:
        if key in first:
            record[key] = first[key]
    return record


@dataclass(frozen=True)
class FieldRegion:
    """Inspector 里某个字段值区的矩形，坐标相对编辑器窗口左上角。

    没有这个矩形就不许"读回"该字段：猜一个区域去识别，读出来的字没有意义。
    """

    x: int
    y: int
    w: int
    h: int
    kind: str = "text"

    def __post_init__(self) -> None:
        if self.w <= 0 or self.h <= 0:
            raise ValueError("字段区域宽高必须为正数")
        if self.kind not in FIELD_KINDS:
            raise ValueError(f"未知字段类型：{self.kind}")

    def as_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h, "ocr": self.kind}

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "FieldRegion":
        if not isinstance(data, Mapping):
            raise ValueError(f"字段区域必须是对象：{data!r}")
        try:
            return cls(
                x=int(data["x"]),
                y=int(data["y"]),
                w=int(data["w"]),
                h=int(data["h"]),
                kind=str(data.get("ocr") or data.get("kind") or "text"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"字段区域不合法：{dict(data)}") from exc

    @property
    def is_vector(self) -> bool:
        return self.kind == "vector"


@dataclass(frozen=True)
class OcrSettings:
    """识别引擎设置。`engine` 为空表示"没有识别能力"——执行器会明确拒绝读回，而不是假装读过。"""

    engine: str = ""
    lang: str = "chi_sim+eng"
    psm: int = 7

    def as_dict(self) -> dict[str, Any]:
        return {"engine": self.engine, "lang": self.lang, "psm": self.psm}

    @property
    def configured(self) -> bool:
        return bool(self.engine) and self.engine not in {"none", "null"}


@dataclass(frozen=True)
class CalibrationProfile:
    """界面操作的等待、焦点策略、字段区域与识别引擎。

    `source` 为 `default` 时表示尚未用人工参考录像标定；
    `reference` 记录录像路径，`timecodes` 记录每个等待值出自录像的哪一段。

    形状约定（calibration/v2）：`fields` 是 `{字段名: FieldRegion}`。
    有矩形才允许"界面读回"（截图 → 识别 → 比对）；没有矩形时退回后端自带读回，
    真实后端会明确拒绝（`READBACK_NOT_CALIBRATED`），不降级成隐藏 API 读值。
    """

    menu_open_wait_ms: int = 1500
    inspector_refresh_wait_ms: int = 1500
    focus_switch_strategy: str = "keyboard"
    source: str = "default"
    reference: str = ""
    schema: str = "calibration/v2"
    app_family: str = "unity"
    window_title: str = "Unity"
    timecodes: Mapping[str, str] = field(default_factory=dict)
    fields: Mapping[str, FieldRegion] = field(default_factory=dict)
    ocr: OcrSettings = field(default_factory=OcrSettings)

    def __post_init__(self) -> None:
        if self.menu_open_wait_ms <= 0 or self.inspector_refresh_wait_ms <= 0:
            raise ValueError("等待时长必须为正数")
        if self.focus_switch_strategy not in {"keyboard", "mouse"}:
            raise ValueError("焦点切换策略只支持 keyboard 或 mouse")
        object.__setattr__(
            self,
            "timecodes",
            {str(key): str(value) for key, value in dict(self.timecodes).items()},
        )
        regions: dict[str, FieldRegion] = {}
        for name, value in dict(self.fields).items():
            regions[str(name)] = value if isinstance(value, FieldRegion) else FieldRegion.from_mapping(value)
        object.__setattr__(self, "fields", regions)
        if not isinstance(self.ocr, OcrSettings):
            object.__setattr__(self, "ocr", OcrSettings(**dict(self.ocr)))

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "app_family": self.app_family,
            "window_title": self.window_title,
            "menu_open_wait_ms": self.menu_open_wait_ms,
            "inspector_refresh_wait_ms": self.inspector_refresh_wait_ms,
            "focus_switch_strategy": self.focus_switch_strategy,
            "source": self.source,
            "reference": self.reference,
            "timecodes": dict(self.timecodes),
            "fields": {name: region.as_dict() for name, region in self.fields.items()},
            "ocr": self.ocr.as_dict(),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "CalibrationProfile":
        if not isinstance(data, Mapping):
            raise ValueError("标定档必须是 JSON 对象")
        raw_fields = data.get("fields") or {}
        if not isinstance(raw_fields, Mapping):
            raise ValueError("fields 必须是「字段名 → 区域」的对象")
        known = {
            "menu_open_wait_ms",
            "inspector_refresh_wait_ms",
            "focus_switch_strategy",
            "source",
            "reference",
            "schema",
            "app_family",
            "window_title",
        }
        kwargs: dict[str, Any] = {key: data[key] for key in known if key in data}
        if "fields" in data:
            kwargs["fields"] = raw_fields
        if "ocr" in data:
            kwargs["ocr"] = data["ocr"]
        if "timecodes" in data:
            kwargs["timecodes"] = data["timecodes"]
        return cls(**kwargs)

    def field_region(self, name: str) -> FieldRegion | None:
        return self.fields.get(str(name))

    @property
    def calibrated(self) -> bool:
        return self.source == "human_reference" and bool(self.reference)


def load_calibration(path: str | Path) -> CalibrationProfile:
    """读取标定档；读不出来就报错，绝不退回默认值去猜坐标。"""

    target = Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise _platform_error(
            "NOT_READY",
            f"找不到标定档：{target}",
            detail_code="CALIBRATION_MISSING",
            field="calibration",
            value=str(target),
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise _platform_error(
            "INVALID_ARGUMENT",
            f"标定档读不出来：{target}",
            detail_code="CALIBRATION_INVALID",
            field="calibration",
            value=str(exc),
        ) from exc
    try:
        return CalibrationProfile.from_mapping(raw)
    except (TypeError, ValueError) as exc:
        raise _platform_error(
            "INVALID_ARGUMENT",
            f"标定档内容不合法：{target}",
            detail_code="CALIBRATION_INVALID",
            field="calibration",
            value=str(exc),
        ) from exc


def save_calibration(profile: CalibrationProfile, path: str | Path) -> Path:
    """把标定档写到磁盘（UTF-8，缩进两格，便于人工核对每个数字的出处）。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(profile.as_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


class Interactor(Protocol):
    """真实界面动作。实现者负责点击/键入/等待，失败要抛出或返回 error。"""

    def perform(
        self,
        subaction: str,
        step: Mapping[str, Any],
        *,
        calibration: CalibrationProfile,
    ) -> Mapping[str, Any]: ...


class Observer(Protocol):
    """界面观测。`observe` 只回答"这一项这一步有没有发生"。"""

    def observe(self, step: Mapping[str, Any], *, item: str, action_id: str = "") -> Mapping[str, Any]: ...

    def read_state(self) -> Mapping[str, Any]: ...

    def collect_changes(self, after_sequence: int) -> Mapping[str, Any]: ...


class NullInteractor:
    """没有 GUI 后端时的占位：一调用就说明"未开始执行"。"""

    def perform(
        self,
        subaction: str,
        step: Mapping[str, Any],
        *,
        calibration: CalibrationProfile,
    ) -> Mapping[str, Any]:
        raise _platform_error(
            "UNSUPPORTED_CAPABILITY",
            "尚未接入界面执行后端；未开始执行，也不会用隐藏 API 代替。",
            detail_code="GUI_EXECUTOR_MISSING",
            field="interactor",
            value=str(step.get("step_id") or ""),
        )


def _subactions_of(step: Mapping[str, Any]) -> list[str]:
    declared = step.get("visible_subactions")
    if isinstance(declared, Sequence) and not isinstance(declared, (str, bytes)) and declared:
        return [str(item) for item in declared]
    action = str(step.get("action") or "")
    return list(DEFAULT_STEP_ACTIONS.get(action, ()))


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


@dataclass
class StepRunner:
    """按配方逐步执行，并把每一步的证据写进 `EvidenceStore`。"""

    store: Any
    interactor: Any
    observer: Any
    recipe: Mapping[str, Any]
    calibration: CalibrationProfile = field(default_factory=CalibrationProfile)
    channel: str = GUI_CHANNEL
    run_id: str = ""
    allow_unknown_channel: bool = False
    allowed_actions: frozenset[str] | None = None
    recording_guard: Callable[[], None] | None = None
    stop_on_unverified_result: bool = False

    def __post_init__(self) -> None:
        self.run_id = self.run_id or f"recipe-{self.recipe.get('recipe_id', 'unknown')}"
        self._sequence = 0
        if self.allowed_actions is None:
            # 与契约一致的动作白名单：配方里出现 `unity.object.delete` 这类动作要当场失败，
            # 而不是"从配方自身推导动作集"——那样差集恒空，什么都能过。
            self.allowed_actions = KNOWN_STEP_ACTIONS

    # ---- 证据 ----------------------------------------------------------

    def _record(self, action_id: str, stage: str, payload: Mapping[str, Any] | None = None) -> int:
        sequence = int(self.store.append(action_id, stage, dict(payload or {})))
        self._sequence = max(self._sequence, sequence)
        return sequence

    # ---- 主流程 --------------------------------------------------------

    def run(self) -> dict[str, Any]:
        steps = [dict(step) for step in self.recipe.get("steps") or []]
        baseline = _as_mapping(self.observer.collect_changes(0))
        last_sequence = int(baseline.get("last_sequence") or 0)

        self._record(
            self.run_id,
            "run_meta",
            {
                "recipe_id": self.recipe.get("recipe_id"),
                "recipe_version": self.recipe.get("version"),
                "title": self.recipe.get("title"),
                "compatible": self.recipe.get("compatible"),
                "verified_by": self.recipe.get("verified_by"),
                "channel": self.channel,
                "calibration": self.calibration.as_dict(),
                "step_count": len(steps),
                # 通道要等证据回来才知道；这里先只记声明值，避免 run_meta 与最终判定互相矛盾。
                "declared_channel": self.channel,
                "declared_demonstration": False,
            },
        )

        report_steps: list[dict[str, Any]] = []
        gaps: list[str] = []

        for index, step in enumerate(steps, start=1):
            if self.recording_guard:
                self.recording_guard()
            result = self._run_step(step, index=index, last_sequence=last_sequence)
            last_sequence = int(result.pop("_last_sequence"))
            report_steps.append(result)
            gaps.extend(result.get("gaps") or [])
            if self.stop_on_unverified_result and result["execution_state"] != "verified":
                break

        failed = [step for step in report_steps if step["state"] != "passed"]
        status = "passed" if report_steps and not failed else "failed"
        demonstration = self.channel == DEMONSTRATION_CHANNEL and status == "passed"
        allowed = set(self.allowed_actions or KNOWN_STEP_ACTIONS)
        unverified = sorted({str(step.get("action")) for step in steps} - allowed)
        if unverified:
            status = "failed"
            demonstration = False
            gaps.extend(f"unverified_action:{action}" for action in unverified)

        report = {
            "recipe_id": self.recipe.get("recipe_id"),
            "recipe_version": self.recipe.get("version"),
            "run_id": self.run_id,
            "status": status,
            "channel": self.channel,
            "demonstration": demonstration,
            "calibration": self.calibration.as_dict(),
            "calibrated": self.calibration.calibrated,
            "steps": report_steps,
            "gaps": gaps,
            "evidence_range": {"first": int(baseline.get("first_sequence") or 0), "last": last_sequence},
            "notice": self._notice(demonstration),
        }
        if self.stop_on_unverified_result:
            report["execution_status"] = (
                "verified" if report_steps and len(report_steps) == len(steps)
                and all(step["execution_state"] == "verified" for step in report_steps)
                else "needs_review"
            )

        self._record(self.run_id, "runner_report", report)
        return report

    def _record_subaction_time(self, action_id: str, subaction: str, started_ns: int) -> None:
        self._record(action_id, "subaction_timing", {"subaction": subaction,
                     "started_monotonic_ns": started_ns, "finished_monotonic_ns": time.monotonic_ns(),
                     "clock_id": getattr(self.store, "clock_id", None)})

    def _notice(self, demonstration: bool) -> str:
        if demonstration:
            return "本运行按界面通道逐步执行，六项可见性逐项留有证据。"
        if self.channel != DEMONSTRATION_CHANNEL:
            return f"本运行的输入通道是 {self.channel}，不是界面操作，不能当作手工演示。"
        return "本运行存在未通过或证据不足的步骤；只有实际发生的部分可以采信。"

    # ---- 单步 ----------------------------------------------------------


    # ---- 证据引用与窗口 --------------------------------------------------

    def _resolve_evidence(
        self,
        raw: Any,
        *,
        action_id: str,
        request_sequence: int,
        window: Mapping[str, Any],
    ) -> tuple[list[int], str]:
        """把观测给的序号解析成"这一步真的留下过"的证据序号。

        序号有两个合法来源，不能混着用也不能凭空的：
        - **本步变更窗口**里的记录（插件变更日志的序号）；
        - **证据库**里属于本步的行走号（ 对得上 ）。
        指向别步、指向不存在的记录、或  这种"看着像 1"的值，一律不认。
        """

        values = list(raw or []) if isinstance(raw, (list, tuple)) else []
        window_sequences = {
            int(entry.get("sequence"))
            for entry in window.get("entries") or []
            if isinstance(entry, Mapping)
            and isinstance(entry.get("sequence"), int)
            and str(entry.get("action_id") or "") == action_id
        }
        resolved: list[int] = []
        problem = ""
        for value in values:
            if type(value) is not int:
                problem = f"证据引用不是整数：{value!r}"
                break
            if value in resolved:
                problem = f"证据引用重复：#{value}"
                break
            if value in window_sequences:
                resolved.append(value)
                continue
            owner = self.store.owner_of(value) if hasattr(self.store, "owner_of") else None
            if owner is None:
                problem = f"证据引用无法解析：#{value}（既不在本步窗口，也不是证据库里的一行）"
                break
            if owner != action_id:
                problem = f"证据引用属于别的步骤：#{value} → {owner}"
                break
            resolved.append(value)
        return resolved, problem

    def _window_gaps(self, window: Mapping[str, Any], action_id: str) -> list[str]:
        """本步必须有且只有一个属于自己的动作窗口。"""

        windows = [
            item
            for item in window.get("windows") or []
            if isinstance(item, Mapping)
        ]
        owned = [item for item in windows if str(item.get("action_id") or "") == action_id]
        if not windows:
            return [f"missing_window:{action_id}:没有动作窗口"]
        if not owned:
            others = ",".join(sorted({str(item.get("action_id") or "") for item in windows}))
            return [f"foreign_window:{action_id}:窗口属于 {others}"]
        if len(owned) > 1:
            return [f"duplicate_window:{action_id}:{len(owned)} 个窗口"]
        return []

    def _run_step(self, step: Mapping[str, Any], *, index: int, last_sequence: int) -> dict[str, Any]:
        action_id = f"{self.run_id}-{step.get('step_id') or f'step{index}'}"
        subactions = _subactions_of(step)
        request_sequence = self._record(
            action_id,
            "step_request",
            {
                "step_id": step.get("step_id"),
                "action": step.get("action"),
                "target": step.get("target"),
                "parameters": step.get("parameters") or {},
                "subactions": subactions,
                "channel": self.channel,
                "calibration": self.calibration.as_dict(),
                "index": index,
            },
        )

        failures: list[str] = []
        performed: list[dict[str, Any]] = []
        for subaction in subactions:
            if self.stop_on_unverified_result and failures:
                break
            if self.recording_guard:
                self.recording_guard()
            started_ns = time.monotonic_ns()
            try:
                outcome = _as_mapping(self.interactor.perform(subaction, step, calibration=self.calibration))
            except Exception as exc:  # noqa: BLE001 - 执行失败要落证据，不能吞
                code = getattr(exc, "code", type(exc).__name__)
                failures.append(f"{subaction}:{code}")
                # 只记错误码等于没有证据：把错误明细里的读回诊断键一起留下。
                performed.append(
                    {"subaction": subaction, "ok": False, "error": code}
                    | _error_diagnostics(exc)
                )
                if self.recording_guard:
                    self._record_subaction_time(action_id, subaction, started_ns)
                    self.recording_guard()
                continue
            ok = bool(outcome.get("ok", True))
            if self.recording_guard:
                self._record_subaction_time(action_id, subaction, started_ns)
                self.recording_guard()
            # 子动作可能带回 read_back/field/raw/expected/match 等诊断字段，
            # 摘要不能只留 detail，否则"通过了什么"同样无法复查。
            performed.append(
                {"subaction": subaction, "ok": ok, "detail": str(outcome.get("detail") or "")}
                | _outcome_diagnostics(outcome)
            )
            if not ok:
                failures.append(f"{subaction}:{outcome.get('error') or 'failed'}")

        raws: dict[str, Any] = {}
        for item in VISIBILITY_ITEMS:
            try:
                raws[item] = _as_mapping(
                    self.observer.observe(step, item=item, action_id=action_id)
                )
            except Exception as exc:  # noqa: BLE001
                raws[item] = {
                    "observed": None,
                    "error": f"观测失败：{type(exc).__name__}: {exc}",
                    "manual_review": True,
                }

        # 先拿变更窗口：证据引用要与本次窗口对账，才能判断"这条序号是不是这一步的"。
        window = _as_mapping(self.observer.collect_changes(last_sequence))
        new_last = int(window.get("last_sequence") or last_sequence)

        observations: dict[str, Any] = {}
        for item in VISIBILITY_ITEMS:
            raw = raws[item]
            evidence, evidence_error = self._resolve_evidence(
                raw.get("evidence"),
                action_id=action_id,
                request_sequence=request_sequence,
                window=window,
            )
            observed = raw.get("observed") if "observed" in raw else None
            # 判"发生"却不给证据引用 = 只有结论没有依据；不能算 pass，也不能悄悄补一条自指序号。
            missing_evidence = observed is True and not evidence and not evidence_error
            payload = {
                "item": item,
                "observed": observed,
                "detail": raw.get("detail") or "",
                "reason": raw.get("reason") or "",
                "error": raw.get("error")
                or evidence_error
                or ("判定为发生，但观测没有给出证据引用" if missing_evidence else ""),
                "manual_review": bool(
                    raw.get("manual_review") or missing_evidence or evidence_error
                ),
                "evidence": evidence,
            }
            self._record(action_id, f"visibility:{item}", payload)
            observations[item] = {
                "observed": observed,
                "detail": payload["detail"],
                "reason": payload["reason"],
                "error": payload["error"],
                "manual_review": payload["manual_review"],
                "evidence": evidence,
            }

        self._record(action_id, "changes", dict(window))

        problems = gui_only_problems(window, allow_unknown=self.allow_unknown_channel)
        quiet = quiet_windows(window)
        window_gaps = self._window_gaps(window, action_id)
        # 以证据为准：声明 gui 但窗口/记录里是隐藏通道时，这一步按隐藏通道判定。
        step_channel = effective_channel(window, self.channel)
        if self.allow_unknown_channel and step_channel == DEMONSTRATION_CHANNEL:
            # 容忍未知通道只用于兼容旧记录：这类运行不能算"界面演示"。
            step_channel = CHANNEL_UNKNOWN
        # 单步评估只判六项可见性；"动作是否在配方里"要在整份配方层面判，
        # 否则拿一步去比它自己，任何动作都会被当成"未在配方中"。
        assessment = assess_visibility(step, observations, channel=step_channel, actions=None)

        gaps = list(assessment.get("gaps") or []) + list(failures) + problems + window_gaps
        state = "passed"
        if failures or problems or not assessment.get("passed"):
            state = "failed"
        elif action_id in quiet:
            state = "needs_review"
            gaps.append(f"quiet_window:{action_id}:记录为空")
        elif window_gaps:
            # 没有本步窗口、或窗口属于别步：不能靠"窗口缺失"静默通过。
            state = "needs_review"
        elif step_channel != DEMONSTRATION_CHANNEL:
            state = "needs_review"
            gaps.append(f"channel:{step_channel}:非界面通道")

        summary = {
            "step_id": step.get("step_id"),
            "action": step.get("action"),
            "target": step.get("target"),
            "state": state,
            "channel": step_channel,
            "declared_channel": self.channel,
            "demonstration": state == "passed" and step_channel == DEMONSTRATION_CHANNEL,
            "subactions": performed,
            # 形状约定（B-6 的结论）：`visibility`/`visibility_states` 是「项名 → 状态串」，
            # `visibility_details` 才是「项名 → 明细」。两者名字太像，取值前先看清形状。
            "visibility": assessment.get("states"),
            "visibility_states": assessment.get("states"),
            "visibility_details": {
                str(item["name"]): dict(item)
                for item in (assessment.get("items") or [])
                if isinstance(item, Mapping) and item.get("name")
            },
            "visibility_items": assessment.get("items"),
            "visibility_summary": summarize_visibility(assessment.get("items") or []),
            "gaps": gaps,
            "provenance": summarize_provenance(window),
            "quiet_window": action_id in quiet,
            "request_sequence": request_sequence,
        }
        if self.stop_on_unverified_result:
            verified = bool(
                not failures and raws["result"].get("verified") is True
                and not window.get("monitor_error")
                and not gui_only_problems(window, allow_unknown=True)
            )
            summary["execution_state"] = "verified" if verified else "needs_review"
            if not verified:
                summary["execution_reason"] = (
                    window.get("monitor_error") or raws["result"].get("reason")
                    or raws["result"].get("error") or "请查看 GUI 动作和变更来源记录"
                )
                summary["review_frame"] = self.observer.capture_review()

        # step_result 也要带上子动作明细：配方级证据里这一条最容易被单独取出来看，
        # 只有 state/failures 时仍然回答不了"读回看见了什么"。
        self._record(
            action_id,
            "step_result",
            {
                "state": state,
                "failures": failures,
                "problems": problems,
                "subactions": performed,
            },
        )
        # 每步证据范围：帧、差分、键鼠事件这些"本步证据"的序号必须落在
        # [request_sequence, evidence_sequence] 之内才算属于本步。先记 step_result
        # 再取上限，让摘要自身（step_summary）不被算进范围——摘要不是证据。
        summary["evidence_range"] = {"first": int(request_sequence), "last": int(self._sequence)}
        summary["evidence_sequence"] = self._sequence
        self._record(action_id, "step_summary", summary)
        summary["_last_sequence"] = new_last
        return summary


def run_recipe(
    *,
    store: Any,
    interactor: Any,
    observer: Any,
    recipe: Mapping[str, Any],
    calibration: CalibrationProfile | None = None,
    channel: str = GUI_CHANNEL,
    run_id: str = "",
    allow_unknown_channel: bool = False,
    recording: Any = None,
    recording_guard: Callable[[], None] | None = None,
    stop_on_unverified_result: bool = False,
) -> dict[str, Any]:
    """一次性入口，方便脚本与测试直接调用。"""

    runner = StepRunner(
        store=store,
        interactor=interactor,
        observer=observer,
        recipe=recipe,
        calibration=calibration or CalibrationProfile(),
        channel=channel,
        run_id=run_id,
        allow_unknown_channel=allow_unknown_channel,
        recording_guard=recording_guard,
        stop_on_unverified_result=stop_on_unverified_result,
    )
    if recording is not None:
        from ..recording.coordinator import run_recorded
        return run_recorded(runner, recording)
    return runner.run()
