"""动作结果对账与恢复决策。

P3 的核心约束是「结果不明不会被自动算成功」。这里的函数只做判断，不发起调用：
调用方先拿到前态、后态与 Unity 侧的原生变更事件，再由本模块给出

* ``verdict``：``applied`` / ``not_applied`` / ``unknown``；
* ``basis``：结论建立在哪些证据上（回执、状态、事件）；
* ``decision``：恢复时该跳过、重试，还是必须人工核查。

判定规则刻意保守：只有「状态读回」能证明效果已经发生；回执和事件只能作为辅助
证据。创建类动作还要求能证明对象不是本来就在，否则一律判 ``unknown``，避免
恢复时重复创建。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from .action_gate import (
    ACTION_COMPONENT,
    ACTION_CREATE,
    ACTION_RENAME,
    ACTION_SCENE_REOPEN,
    ACTION_SCENE_SAVE,
    ACTION_TRANSFORM,
)

APPLIED = "applied"
NOT_APPLIED = "not_applied"
UNKNOWN = "unknown"

NO_RETRY = "no_retry"
RETRY_SAFE = "retry_safe"
RETRY_WITH_LOOKUP = "retry_with_lookup"
INSPECT = "inspect"

POSITION_TOLERANCE = 1e-4

#: 变更事件种类与契约动作的对应关系，用于把原生事件归到动作上。
_EVENT_KINDS: dict[str, tuple[str, ...]] = {
    ACTION_CREATE: ("created", "object_created"),
    ACTION_RENAME: ("renamed", "object_renamed"),
    ACTION_TRANSFORM: ("transformed", "object_transformed"),
    ACTION_COMPONENT: ("component_added", "object_component_added", "structure_changed"),
    ACTION_SCENE_SAVE: ("scene_saved", "object_saved"),
    ACTION_SCENE_REOPEN: ("scene_reopened", "scene_opened"),
}


def build_intent(
    action: str,
    *,
    target_name: str | None = None,
    parameters: Mapping[str, Any] | None = None,
    action_id: str = "",
    idempotency_key: str = "",
) -> dict[str, Any]:
    """把契约动作归一成对账用的意图描述。"""

    return {
        "action": action,
        "action_id": action_id,
        "target_name": target_name,
        "parameters": dict(parameters or {}),
        "idempotency_key": idempotency_key,
    }


def observation_objects(state: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """把两种状态载荷归一成 ``{对象名: 观测}``。

    Unity 侧 P2 的 ``others`` 只是名字到位置的映射，P3 的 ``objects`` 是完整列表；
    两种形状都要能读，否则对账会被载荷格式绑死。
    """

    normalized: dict[str, dict[str, Any]] = {}
    if not state:
        return normalized

    objects = state.get("objects")
    if isinstance(objects, list):
        for item in objects:
            if not isinstance(item, Mapping):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            normalized[name] = {
                "global_id": item.get("global_id") or item.get("target_id") or "",
                "position": _vector(item.get("position")),
                "components": tuple(item.get("components") or ()),
                "active": bool(item.get("active", True)),
            }
        target_name = state.get("target_name")
        if isinstance(target_name, str) and target_name and target_name not in normalized:
            normalized[target_name] = {
                "global_id": state.get("target_id") or "",
                "position": _vector(state.get("position")),
                "components": tuple(state.get("components") or ()),
                "active": True,
            }
        return normalized

    others = state.get("others")
    if isinstance(others, Mapping):
        for name, position in others.items():
            normalized[str(name)] = {
                "global_id": "",
                "position": _vector(position),
                "components": (),
                "active": True,
            }
    target_name = state.get("target_name")
    if isinstance(target_name, str) and target_name:
        normalized[target_name] = {
            "global_id": state.get("target_id") or "",
            "position": _vector(state.get("position")),
            "components": tuple(state.get("components") or ()),
            "active": True,
        }
    return normalized


def reconcile_action(
    *,
    intent: Mapping[str, Any],
    before_state: Mapping[str, Any] | None,
    after_state: Mapping[str, Any] | None,
    changes: Sequence[Mapping[str, Any]] = (),
    receipt: Mapping[str, Any] | None = None,
    change_log_gaps: Sequence[str] = (),
    observed_at_ms: int | None = None,
) -> dict[str, Any]:
    """综合回执、状态与事件，判断动作是否真的发生。"""

    action = str(intent.get("action") or "")
    before = observation_objects(before_state)
    after = observation_objects(after_state)
    expected = _expectation(intent, before)

    effect = _effect_holds(
        action, intent, before, after, expected, before_state=before_state, after_state=after_state
    )
    matching_changes = _matching_changes(action, intent, changes)
    gaps = _gaps(
        action=action,
        intent=intent,
        changes=changes,
        matching=matching_changes,
        change_log_gaps=change_log_gaps,
        receipt=receipt,
        observed_at_ms=observed_at_ms,
        after=after,
    )

    receipt_ok = _receipt_ok(receipt)
    receipt_reports_failure = receipt is not None and not receipt_ok and _receipt_has_payload(receipt)

    if effect is True:
        # 状态能证明效果：这是唯一允许判 applied 的依据。
        basis = "state"
        if receipt_ok:
            basis = "receipt+state"
        verdict = APPLIED
        decision = NO_RETRY
    elif effect is False and not receipt_reports_failure:
        verdict = NOT_APPLIED
        decision = RETRY_WITH_LOOKUP if action == ACTION_CREATE else RETRY_SAFE
        basis = "state"
    elif effect is False and receipt_reports_failure:
        verdict = NOT_APPLIED
        decision = RETRY_SAFE if action != ACTION_CREATE else RETRY_WITH_LOOKUP
        basis = "receipt+state"
    else:
        verdict = UNKNOWN
        decision = INSPECT
        basis = "events" if matching_changes else "none"

    if verdict == NOT_APPLIED and receipt is not None and receipt.get("reconciled") is True:
        # 插件侧已判定"目标状态本来就在"，平台再按创建意图重试只会重复调用。
        decision = NO_RETRY
        gaps = _append_once(gaps, "already_satisfied")

    if verdict == APPLIED and matching_changes and not receipt_ok:
        gaps = _append_once(gaps, "reconciled_without_receipt")
    if verdict == APPLIED and action == ACTION_CREATE and not receipt_ok:
        if not _has_kind(matching_changes, "created"):
            # 对象在前态不存在、后态存在，但没有创建事件也没有回执：可能是人手工建的。
            verdict = UNKNOWN
            decision = INSPECT
            basis = "events"
            gaps = _append_once(gaps, "creation_provenance_unknown")
    if verdict == UNKNOWN and not gaps:
        gaps = _append_once(gaps, "reconciliation_inconclusive")

    return {
        "action_id": intent.get("action_id") or "",
        "action": action,
        "target_name": intent.get("target_name"),
        "verdict": verdict,
        "basis": basis,
        "decision": decision,
        "expected": expected,
        "effect_observed": effect,
        "receipt_received": receipt is not None,
        "receipt_ok": receipt_ok,
        "matching_change_sequences": [item.get("sequence") for item in matching_changes],
        "gaps": list(gaps),
        "observed": _observed(action, intent, after, after_state),
    }


def recovery_steps(reconciliation: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把对账结论翻译成恢复动作；不明结果绝不直接重放。"""

    verdict = reconciliation.get("verdict")
    decision = reconciliation.get("decision")
    if verdict == APPLIED or decision == NO_RETRY:
        return []
    if decision in {RETRY_SAFE, RETRY_WITH_LOOKUP}:
        return [
            {
                "step": "retry",
                "lookup_first": decision == RETRY_WITH_LOOKUP,
                "reason": "上一次调用没有产生可读回的效果",
            }
        ]
    return [
        {"step": "inspect", "reason": "状态与事件无法证明动作是否发生"},
        {"step": "operator_review", "reason": "结果不明时不得自动重放"},
    ]


def analyse_change_log(
    records: Sequence[Mapping[str, Any]],
    *,
    since_sequence: int | None = None,
    expected_action_id: str | None = None,
) -> dict[str, Any]:
    """检查变更日志本身的完整性：缺口、重复、乱序、无法归因。"""

    gaps: list[str] = []
    duplicates: list[int] = []
    unattributed: list[int] = []
    out_of_order: list[int] = []

    ordered = sorted(
        (item for item in records if not item.get("duplicate_of")),
        key=lambda item: int(item.get("sequence") or 0),
    )
    last_sequence = since_sequence
    previous: Mapping[str, Any] | None = None
    # 重复记录只是同一修改的第二份凭据：序号仍在，不能算成缺口。
    known = {int(item.get("sequence") or 0) for item in records}

    for record in ordered:
        sequence = int(record.get("sequence") or 0)
        if last_sequence is not None and sequence > last_sequence + 1:
            missing = [n for n in range(last_sequence + 1, sequence) if n not in known]
            if missing:
                gaps.append(f"sequence_gap:{last_sequence}->{sequence}")
        if last_sequence is not None and sequence <= last_sequence:
            out_of_order.append(sequence)
        last_sequence = sequence

        if record.get("action_id") in (None, "") :
            unattributed.append(sequence)
        elif expected_action_id and record.get("action_id") != expected_action_id:
            unattributed.append(sequence)

        if previous is not None and _same_change(previous, record):
            duplicates.append(sequence)
        previous = record

    for code in (record.get("gaps") for record in records):
        if not code:
            continue
        for item in code if isinstance(code, (list, tuple)) else (code,):
            if item not in gaps:
                gaps.append(str(item))

    return {
        "record_count": len(ordered),
        "first_sequence": ordered[0].get("sequence") if ordered else None,
        "last_sequence": ordered[-1].get("sequence") if ordered else None,
        "gaps": gaps,
        "duplicates": duplicates,
        "unattributed": unattributed,
        "out_of_order": out_of_order,
        "complete": not gaps and not out_of_order,
    }


def _position_of(parameters: Mapping[str, Any]) -> list[float] | None:
    """Transform 参数有两种写法：position 向量，或 x/y/z 三个标量。"""
    position = _vector(parameters.get("position"))
    if position is not None:
        return position
    axes = [parameters.get(key) for key in ("x", "y", "z")]
    if any(axis is None for axis in axes):
        return None
    try:
        return [float(axes[0]), float(axes[1]), float(axes[2])]
    except (TypeError, ValueError):
        return None


def _expectation(intent: Mapping[str, Any], before: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    action = str(intent.get("action") or "")
    parameters = intent.get("parameters") or {}
    target = intent.get("target_name")

    if action == ACTION_CREATE:
        return {"exists": True, "name": parameters.get("name") or target}
    if action == ACTION_RENAME:
        return {"exists": True, "name": parameters.get("name"), "previous_name": target}
    if action == ACTION_TRANSFORM:
        return {"position": _position_of(parameters)}
    if action == ACTION_COMPONENT:
        return {"component": parameters.get("component_type")}
    if action == ACTION_SCENE_SAVE:
        return {"is_dirty": False, "active_scene": parameters.get("scene_resource_id")}
    if action == ACTION_SCENE_REOPEN:
        return {"active_scene": parameters.get("scene_resource_id")}
    return {"action": action, "before_known": bool(before)}


def _effect_holds(
    action: str,
    intent: Mapping[str, Any],
    before: Mapping[str, dict[str, Any]],
    after: Mapping[str, dict[str, Any]],
    expected: Mapping[str, Any],
    *,
    before_state: Mapping[str, Any] | None = None,
    after_state: Mapping[str, Any] | None = None,
) -> bool | None:
    parameters = intent.get("parameters") or {}
    target = intent.get("target_name")

    if action == ACTION_CREATE:
        name = expected.get("name")
        if not isinstance(name, str) or not name:
            return None
        if name not in after:
            return False
        # 同名对象本来就存在时，无法证明这次真的创建了它。
        if name in before:
            # 同名对象本来就在：只有 global_id 变了才算真的新建，否则视为未发生。
            return after[name].get("global_id") != before[name].get("global_id")
        return True

    if action == ACTION_RENAME:
        new_name = parameters.get("name")
        if not isinstance(new_name, str) or not new_name:
            return None
        if new_name not in after:
            return False
        if target and target in after and target != new_name:
            return False
        return True

    if action == ACTION_TRANSFORM:
        if not target or target not in after:
            return False
        wanted = _position_of(parameters)
        if wanted is None:
            return None
        actual = after[target].get("position")
        return actual is not None and _same_vector(wanted, actual)

    if action == ACTION_COMPONENT:
        if not target or target not in after:
            return False
        component = parameters.get("component_type")
        if not isinstance(component, str) or not component:
            return None
        return component in after[target].get("components", ())

    if action == ACTION_SCENE_SAVE:
        if not isinstance(after_state, Mapping) or "is_dirty" not in after_state:
            return None
        return bool(after_state.get("is_dirty")) is False

    if action == ACTION_SCENE_REOPEN:
        scene = parameters.get("scene_resource_id") or parameters.get("active_scene")
        if not isinstance(scene, str) or not scene:
            return None
        if not isinstance(after_state, Mapping):
            return None
        actual = after_state.get("active_scene")
        if not isinstance(actual, str) or not actual:
            return None
        return _scene_matches(actual, scene)

    return None


def _observed(
    action: str,
    intent: Mapping[str, Any],
    after: Mapping[str, dict[str, Any]],
    after_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    target = intent.get("target_name")
    parameters = intent.get("parameters") or {}
    state = after_state if isinstance(after_state, Mapping) else {}
    if action == ACTION_CREATE:
        name = parameters.get("name") or target
        return {"objects": sorted(after), "created_name_present": name in after if name else None}
    if action == ACTION_RENAME:
        return {
            "objects": sorted(after),
            "previous_name_present": (target in after) if target else None,
            "new_name_present": (parameters.get("name") in after) if parameters.get("name") else None,
        }
    if action in {ACTION_TRANSFORM, ACTION_COMPONENT}:
        item = after.get(target) if target else None
        return {
            "target_present": item is not None,
            "position": item.get("position") if item else None,
            "components": list(item.get("components", ())) if item else [],
        }
    return {"is_dirty": state.get("is_dirty"), "active_scene": state.get("active_scene")}


def _matching_changes(
    action: str,
    intent: Mapping[str, Any],
    changes: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    wanted_kinds = _EVENT_KINDS.get(action, ())
    action_id = intent.get("action_id")
    target = intent.get("target_name")
    parameters = intent.get("parameters") or {}
    # 重命名后事件里只有新名字，旧名字只出现在 previous_value 里。
    allowed_names = {target} if target else set()
    if action == ACTION_RENAME and parameters.get("name"):
        allowed_names.add(str(parameters["name"]))
    matched: list[Mapping[str, Any]] = []

    for record in changes:
        if record.get("duplicate_of"):
            # 同一次修改既走原生事件又走属性钩子，后来者已被标成重复。
            continue
        attributed = record.get("action_id")
        if action_id:
            # 有归因要求时，无归属的事件不能算作本次动作的证据。
            if not attributed or attributed != action_id:
                continue
        kind = str(record.get("kind") or "")
        if wanted_kinds and kind not in wanted_kinds:
            continue
        if allowed_names and record.get("object_name") not in (None, "") and record.get("object_name") not in allowed_names:
            # 场景动作只关心场景级事件，不按对象名过滤。
            if action not in {ACTION_SCENE_SAVE, ACTION_SCENE_REOPEN}:
                continue
        matched.append(record)
    return matched


def _gaps(
    *,
    action: str,
    intent: Mapping[str, Any],
    changes: Sequence[Mapping[str, Any]],
    matching: Sequence[Mapping[str, Any]],
    change_log_gaps: Sequence[str],
    receipt: Mapping[str, Any] | None,
    observed_at_ms: int | None,
    after: Mapping[str, dict[str, Any]],
) -> list[str]:
    gaps: list[str] = []
    for item in change_log_gaps:
        gaps = _append_once(gaps, str(item))

    if not matching:
        gaps = _append_once(gaps, "change_event_missing")
    if receipt is None:
        gaps = _append_once(gaps, "receipt_missing")

    attributed = [record for record in changes if record.get("action_id")]
    if changes and not attributed:
        gaps = _append_once(gaps, "change_unattributed")

    if observed_at_ms is not None:
        for record in changes:
            at = record.get("at_unix_ms")
            if isinstance(at, int) and at > observed_at_ms:
                gaps = _append_once(gaps, "change_event_late")
                break

    if action == ACTION_CREATE:
        name = (intent.get("parameters") or {}).get("name") or intent.get("target_name")
        if name and name in after and matching and not _has_kind(matching, "created"):
            gaps = _append_once(gaps, "creation_provenance_unknown")
    return gaps


def _has_kind(records: Sequence[Mapping[str, Any]], kind: str) -> bool:
    return any(str(record.get("kind") or "") == kind for record in records)


def _receipt_ok(receipt: Mapping[str, Any] | None) -> bool:
    if not receipt:
        return False
    return bool(receipt.get("success")) and not receipt.get("error")


def _receipt_has_payload(receipt: Mapping[str, Any]) -> bool:
    return bool(receipt) and ("success" in receipt)


def _same_change(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return (
        left.get("kind") == right.get("kind")
        and left.get("object_name") == right.get("object_name")
        and left.get("action_id") == right.get("action_id")
    )


def _vector(value: Any) -> list[float] | None:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            return [float(item) for item in value]
        except (TypeError, ValueError):
            return None
    return None


def _same_vector(left: Iterable[float], right: Iterable[float]) -> bool:
    return all(abs(float(a) - float(b)) <= POSITION_TOLERANCE for a, b in zip(left, right))


def _scene_matches(actual: str, wanted: str) -> bool:
    return actual.replace("\\", "/").strip("/").casefold() == wanted.replace("\\", "/").strip("/").casefold()


def _append_once(items: list[str], value: str) -> list[str]:
    return items if value in items else [*items, value]
