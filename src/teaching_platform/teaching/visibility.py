"""可见性契约：六项必需、四种状态，缺一即视为没有可见性证据。

计划书 9.6（第 566—586 行）要求每一步都要能说明：入口、目标、交互、提交、结果、
可读与上下文。状态只有四种，且"不适用"必须由配方**事先**声明理由——失败后再删项
一律算作质量缺陷（这里直接判 `fail`）。

这里的判定只回答"有没有证据、证据是否指向可见交互"，不回答"界面好不好用"。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

VISIBILITY_ITEMS: tuple[str, ...] = (
    "entry",
    "target",
    "interaction",
    "commit",
    "result",
    "readability",
)

#: 早期草案把它叫 ``readback_context``；两个名字都指向"可读与上下文"，互相兼容。
ITEM_ALIASES: dict[str, str] = {
    "readback_context": "readability",
    "readability": "readability",
}

ITEM_LABELS: dict[str, str] = {
    "entry": "入口（打开哪个面板／菜单）",
    "target": "目标（点中的是哪个对象）",
    "interaction": "交互（真实点击或键入）",
    "commit": "提交（确认／回车／保存）",
    "result": "结果（界面可见的变化）",
    "readability": "可读与上下文（读回值与环境）",
}

VISIBILITY_STATES: tuple[str, ...] = ("not_evaluated", "pass", "fail", "needs_review")
STATE_NOT_APPLICABLE = "not_applicable"

GUI_CHANNEL = "gui"
API_CHANNELS = frozenset({"editor_api", "script", "mcp"})


@dataclass(frozen=True)
class VisibilityItem:
    """配方里对某一项可见性的声明。"""

    name: str
    required: bool = True
    not_applicable_reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "required": self.required,
            "not_applicable_reason": self.not_applicable_reason,
        }


def recipe_items(recipe: Mapping[str, Any]) -> tuple[VisibilityItem, ...]:
    """从配方读出六项声明；缺失的项按"必需且未声明"处理。"""

    declared = recipe.get("visibility")
    if not isinstance(declared, Mapping):
        return tuple(VisibilityItem(name=name, required=True) for name in VISIBILITY_ITEMS)

    items: list[VisibilityItem] = []
    for name in VISIBILITY_ITEMS:
        entry = declared.get(name)
        if entry is None:
            for alias, canonical in ITEM_ALIASES.items():
                if canonical == name and alias in declared:
                    entry = declared.get(alias)
                    break
        if not isinstance(entry, Mapping):
            items.append(VisibilityItem(name=name, required=True))
            continue
        required = bool(entry.get("required", True))
        reason = str(entry.get("not_applicable_reason") or "").strip()
        if not required and not reason:
            # 声明"不适用"却没给理由：配方本身不合格，交由 planner 的 schema 检查报错；
            # 这里按必需处理，避免"声明成不适用"成为逃避检查的后门。
            items.append(VisibilityItem(name=name, required=True))
            continue
        items.append(VisibilityItem(name=name, required=required, not_applicable_reason=reason))
    return tuple(items)


def _observation_of(observations: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    value = observations.get(name)
    return value if isinstance(value, Mapping) else None


def _item_state(
    item: VisibilityItem,
    observation: Mapping[str, Any] | None,
    *,
    channel: str,
) -> tuple[str, str, list[int]]:
    """返回 (状态, 原因, 证据序号)。"""

    if not item.required:
        return STATE_NOT_APPLICABLE, item.not_applicable_reason, []

    if observation is None:
        return "not_evaluated", "配方要求该步可见，但证据里没有这一项", []

    evidence = [int(value) for value in observation.get("evidence") or [] if isinstance(value, int)]
    observed = observation.get("observed")
    error = str(observation.get("error") or "").strip()

    if error:
        state = "needs_review" if observation.get("manual_review") else "fail"
        return state, error, evidence
    if observed is True:
        if item.name == "interaction" and channel in API_CHANNELS:
            # 后台改值后把数值展示出来，不满足"交互"这一项。
            return "fail", f"交互项来自 {channel} 通道，不是真实点击或键入", evidence
        return "pass", "", evidence
    if observed is False:
        return "fail", str(observation.get("reason") or "观测到该项没有发生"), evidence
    return "not_evaluated", "观测结果既非发生也非未发生", evidence


def assess_visibility(
    recipe: Mapping[str, Any],
    observations: Mapping[str, Any],
    *,
    channel: str = GUI_CHANNEL,
    actions: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """按配方评估一步的可见性。

    - `observations`：`{item: {"observed": bool, "evidence": [序号], "error": str}}`
    - `channel`：这一步的实际输入通道；交互项只在 `gui` 下可能通过。
    - `actions`：本次执行涉及的配方动作；不在配方里的动作一律 `unverified`。
    """

    items = recipe_items(recipe)
    declared_not_applicable = {item.name: item.not_applicable_reason for item in items if not item.required}
    unknown = sorted(set(observations) - set(VISIBILITY_ITEMS))
    results: list[dict[str, Any]] = []
    gaps: list[str] = []

    for item in items:
        state, reason, evidence = _item_state(item, _observation_of(observations, item.name), channel=channel)
        declared = item.name in declared_not_applicable
        if state == STATE_NOT_APPLICABLE:
            if not declared:
                # 事后把项删掉（未在配方声明不适用）→ 直接算失败。
                state, reason = "fail", "该步未在配方里声明不适用，不能事后删除"
            else:
                # 四态里没有"不适用"：声明豁免的项按"本轮未评估"记，
                # 既有配方里的理由可查，又不会被当成通过。
                state = "not_evaluated"
                reason = f"配方已声明本项不适用：{reason or '未填写理由'}（本轮未评估）"
        results.append(
            {
                "name": item.name,
                "label": ITEM_LABELS[item.name],
                "state": state,
                "reason": reason,
                "evidence": evidence,
            }
        )
        if state in {"fail", "needs_review"} or (state == "not_evaluated" and not declared):
            gaps.append(f"visibility:{item.name}:{state}")

    for name in unknown:
        gaps.append(f"visibility:{name}:unknown_item")

    unverified = _unverified_actions(recipe, actions)
    passed = not gaps and not unverified
    return {
        "states": {item["name"]: item["state"] for item in results},
        "items": results,
        "gaps": gaps,
        "unverified_actions": unverified,
        "declared_not_applicable": declared_not_applicable,
        "channel": channel,
        "passed": passed,
    }


def _recipe_actions(recipe: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for step in recipe.get("steps") or recipe.get("actions") or []:
        if isinstance(step, Mapping):
            action = step.get("action")
            if isinstance(action, str) and action:
                names.add(action)
    return names


def _unverified_actions(recipe: Mapping[str, Any], actions: Sequence[Mapping[str, Any]] | None) -> list[str]:
    if actions is None:
        return []
    known = _recipe_actions(recipe)
    return sorted({str(item.get("action")) for item in actions if str(item.get("action")) not in known})


def summarize(items: Iterable[Mapping[str, Any]]) -> str:
    """把逐项状态压成一句人话，给报告与页面复用。"""

    counts: dict[str, int] = {}
    for item in items:
        state = str(item.get("state"))
        counts[state] = counts.get(state, 0) + 1
    parts = [f"{state}×{count}" for state, count in sorted(counts.items())]
    return "、".join(parts) if parts else "无可见性记录"
