"""输入来源溯源：区分"真实界面操作"与"隐藏 API 调用"。

P6 的通过标准明确写着：失败不能通过隐藏 API 补做后标记成手工演示成功。要能判这一条，
证据里必须带**发起方声明的输入通道**，而不是只看"哪个监听器看见了这次改动"。

通道三值：
- `gui`：真实鼠标键盘（含基于菜单路径的键盘导航）；
- `editor_api`：插件工具（`teaching_apply_action` 之类）直接改编辑器；
- `script`：脚本或命令行批量操作。

缺通道一律记 `unknown`，并算作溯源缺口——宁可判"不明"，也不默认成 GUI。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

CHANNEL_GUI = "gui"
CHANNEL_EDITOR_API = "editor_api"
CHANNEL_SCRIPT = "script"
CHANNEL_UNKNOWN = "unknown"
KNOWN_CHANNELS = (CHANNEL_GUI, CHANNEL_EDITOR_API, CHANNEL_SCRIPT)
HIDDEN_CHANNELS = frozenset({CHANNEL_EDITOR_API, CHANNEL_SCRIPT})


def _entries(changes: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    entries = changes.get("entries")
    return [item for item in entries if isinstance(item, Mapping)] if isinstance(entries, list) else []


def _windows(changes: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    windows = changes.get("windows")
    return [item for item in windows if isinstance(item, Mapping)] if isinstance(windows, list) else []


def _channel_of(item: Mapping[str, Any]) -> str:
    raw = item.get("input_channel") or item.get("inputChannel")
    value = str(raw).strip() if raw is not None else ""
    return value if value in KNOWN_CHANNELS else CHANNEL_UNKNOWN


def channel_counts(changes: Mapping[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in _entries(changes):
        channel = _channel_of(entry)
        counts[channel] = counts.get(channel, 0) + 1
    return counts


def window_channels(changes: Mapping[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for window in _windows(changes):
        channel = _channel_of(window)
        counts[channel] = counts.get(channel, 0) + 1
    return counts


def missing_channel_sequences(changes: Mapping[str, Any]) -> list[int]:
    return [int(entry["sequence"]) for entry in _entries(changes) if _channel_of(entry) == CHANNEL_UNKNOWN and "sequence" in entry]


def hidden_channel_sequences(changes: Mapping[str, Any]) -> list[int]:
    return [int(entry["sequence"]) for entry in _entries(changes) if _channel_of(entry) in HIDDEN_CHANNELS and "sequence" in entry]


def gui_only_problems(
    changes: Mapping[str, Any],
    *,
    allow_unknown: bool = False,
    sources: Sequence[str] | None = None,
) -> list[str]:
    """检查一段变更窗口是否只由界面输入产生。

    `sources` 可以限定只检查某些发起方（例如只看 `action_executor` 自报的记录），
    默认检查全部记录——包括 `object_change_events` 与 `undo_modifications`。
    """

    if sources is not None:
        allowed = set(sources)
        entries = [entry for entry in _entries(changes) if str(entry.get("source")) in allowed]
    else:
        entries = _entries(changes)

    problems: list[str] = []
    for entry in entries:
        channel = _channel_of(entry)
        sequence = entry.get("sequence")
        if channel in HIDDEN_CHANNELS:
            problems.append(f"hidden_channel:{channel}@#{sequence}")
        elif channel == CHANNEL_UNKNOWN and not allow_unknown:
            problems.append(f"unknown_channel@#{sequence}")

    # 动作窗口单独检查：一个动作可能没有产生任何变更记录（例如无效果或失败），
    # 只看记录会把"隐藏 API 调用"漏成"没有输入来源"。
    for window in _windows(changes):
        # 与记录一致：未知/拼错的通道一律折成 unknown，不能因为写了别的字符串就静默通过。
        channel = _channel_of(window)
        action_id = str(window.get("action_id") or "")
        if channel in HIDDEN_CHANNELS:
            problems.append(f"hidden_channel:{channel}@window:{action_id}")
        elif channel == CHANNEL_UNKNOWN and not allow_unknown:
            problems.append(f"unknown_channel@window:{action_id}")

    return problems


def effective_channel(changes: Mapping[str, Any], declared: str = CHANNEL_GUI) -> str:
    """这一步实际是哪个通道做的。

    调用方可以声明 `gui`，但证据里出现隐藏通道时以证据为准：
    否则"声明写 gui、实际走 API"就能把交互项混过去。
    """

    for item in list(_entries(changes)) + list(_windows(changes)):
        channel = _channel_of(item)
        if channel in HIDDEN_CHANNELS:
            return channel
    return declared


def quiet_windows(changes: Mapping[str, Any]) -> list[str]:
    """声明为界面通道、却一条变更记录都没留下的动作窗口。

    这不算伪造证据——有些界面动作本来就不产生变更（例如把手柄值改回原值）。
    但它也不能被当成"已验证的界面演示"：返回动作 ID，交给调用方标 `needs_review`。
    """

    recorded = {str(entry.get("action_id")) for entry in _entries(changes)}
    quiet: list[str] = []
    for window in _windows(changes):
        action_id = str(window.get("action_id") or "")
        if not action_id or action_id in recorded:
            continue
        if _channel_of(window) == CHANNEL_GUI:
            quiet.append(action_id)
    return quiet


def summarize(changes: Mapping[str, Any]) -> dict[str, Any]:
    counts = channel_counts(changes)
    windows = window_channels(changes)
    problems = gui_only_problems(changes)
    quiet = quiet_windows(changes)
    return {
        "channel_counts": counts,
        "window_counts": windows,
        "hidden_sequences": hidden_channel_sequences(changes),
        "missing_sequences": missing_channel_sequences(changes),
        "gui_only": not problems,
        "problems": problems,
        "quiet_windows": quiet,
    }


def assert_gui_only(changes: Mapping[str, Any], *, allow_unknown: bool = False) -> None:
    """给"GUI 切片"用：一旦出现隐藏通道就立刻失败，不进入结论计算。"""

    from ..core.errors import PlatformError

    problems = gui_only_problems(changes, allow_unknown=allow_unknown)
    if problems:
        raise PlatformError(
            "EVIDENCE_GAP",
            "这段证据里含有非界面输入来源，不能当作界面演示。",
            side_effect_state="unknown",
            retry_policy="needs_operator",
            details=[
                {"code": "INPUT_CHANNEL_NOT_GUI", "field": "changes", "message": item}
                for item in problems[:10]
            ],
        )


def explain(problems: Iterable[str]) -> str:
    items = list(problems)
    if not items:
        return "全部变更都来自界面输入"
    return "存在非界面输入：" + "、".join(items[:5])
