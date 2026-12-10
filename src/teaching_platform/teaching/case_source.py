"""从"一个 Unity 案例源文件"得到可复刻的动作序列。

输入形态只有一种：案例已经在一个 Unity 工程里打开——``.unity`` 场景、整包工程、别人的
样例项目都算，平台不解析 YAML，也不猜看不见的对象，只读"编辑器自己报出来的当前状态"。

三步：
1. ``capture_case(reader)``：调只读工具读回当前状态，归一成 :class:`CaseSnapshot`；
2. ``plan_from_case(snapshot, current)``：算出把干净场景变成该案例需要哪些白名单动作，
   表达不了的部分（导入模型、只读资源、未知字段）如实进 ``gaps``；
3. ``case_to_template(snapshot, ...)``：把动作序列落成结构化模板，交给已有的 P4 模板执行链
   去真的做一遍并留下时间线。

关键的诚实边界：这里的"复刻"是"按读到的状态在干净场景里重做"，不是"把源文件搬过来"。
对象如果不是六种图元之一（例如导入的模型、角色、灯光），本平台造不出来，只能记缺口。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..core.errors import PlatformError
from ..core.templates import validate_template
from ..evidence.checkpoints import (
    CHECKPOINT_MILESTONE,
    Checkpoint,
    capture_checkpoint,
    checkpoint_payload,
    restore_actions,
)

CASE_SOURCE_VERSION = 1

#: 只读读取器的签名：无参调用，返回 ``teaching_read_scene`` 的 ``data`` 段。
Reader = Callable[[], Mapping[str, Any]]

_TEMPLATE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{3,120}$")

#: 模板里允许出现的动作，和 ``core.templates`` 的 schema 保持一致。
KNOWN_ACTIONS = frozenset(
    {
        "unity.object.create_primitive",
        "unity.object.rename",
        "unity.transform.set",
        "unity.component.add",
        "unity.scene.save",
        "unity.scene.reopen",
        "unity.object.delete",
        "unity.hierarchy.reparent",
        "unity.material.set",
    }
)


@dataclass(frozen=True)
class CaseSnapshot:
    """一个案例的只读快照：它是什么样，就记成什么样。"""

    case_id: str
    scene_path: str
    checkpoint: Checkpoint
    objects: tuple[Mapping[str, Any], ...]
    digest: str
    source: str = "unity_read_scene"
    captured_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "scene_path": self.scene_path,
            "object_count": len(self.objects),
            "digest": self.digest,
            "source": self.source,
            "captured_at": self.captured_at,
            "objects": [dict(item) for item in self.objects],
            "checkpoint": checkpoint_payload(self.checkpoint),
        }


def _require_mapping(raw: Any, *, what: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise PlatformError(
            "INVALID_ARGUMENT",
            f"{what}需要返回状态对象；读不到状态就无法反推动作。",
            details=[{"code": "CASE_STATE_UNAVAILABLE", "field": "state", "message": type(raw).__name__}],
        )
    return raw


def capture_case(
    reader: Reader,
    *,
    captured_at: str = "",
    source: str = "unity_read_scene",
) -> CaseSnapshot:
    """读一次案例状态并固化成快照；不做任何写入。"""

    raw = _require_mapping(reader(), what="案例读取器")
    if not raw.get("objects") and not raw.get("others"):
        raise PlatformError(
            "PRECONDITION_FAILED",
            "案例里没有任何对象可读；请先确认打开的是案例场景。",
            details=[{"code": "CASE_EMPTY", "field": "objects", "message": "0 objects"}],
        )

    checkpoint = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=raw,
        evidence_sequence=0,
        label="案例源快照",
    )
    digest = checkpoint.digest or checkpoint.checkpoint_id
    return CaseSnapshot(
        case_id=f"case-{digest[:12]}",
        scene_path=checkpoint.scene_path,
        checkpoint=checkpoint,
        objects=checkpoint.objects,
        digest=digest,
        source=source,
        captured_at=captured_at,
    )


def _empty_state(snapshot: CaseSnapshot) -> dict[str, Any]:
    return {"objects": [], "active_scene": snapshot.scene_path}


def plan_from_case(
    snapshot: CaseSnapshot,
    current: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """算出"从当前状态做到案例状态"的动作序列。

    ``current`` 省略时按"干净空场景"计算，得到的就是这个案例的完整制作路径。
    """

    state = _require_mapping(current, what="当前状态") if current is not None else _empty_state(snapshot)
    plan = restore_actions(snapshot.checkpoint, state)

    wanted = len(snapshot.objects)
    created = [
        action["target_name"]
        for action in plan["actions"]
        if action["action"] == "unity.object.create_primitive"
    ]
    unsupported_objects = sorted(
        {
            parts[1]
            for parts in (gap.split(":", 2) for gap in plan["gaps"])
            if len(parts) >= 2 and parts[0] == "missing_object"
        }
    )

    return {
        "case_id": snapshot.case_id,
        "case_version": CASE_SOURCE_VERSION,
        "scene_path": snapshot.scene_path,
        "actions": [dict(action) for action in plan["actions"]],
        "gaps": list(plan["gaps"]),
        "expressible": bool(plan["expressible"]),
        "coverage": {
            "objects_in_case": wanted,
            "objects_recreatable": len(created),
            "objects_unsupported": len(unsupported_objects),
            "actions": len(plan["actions"]),
        },
        "unsupported_objects": unsupported_objects,
        "source": snapshot.source,
        "digest": snapshot.digest,
    }


def _step_id(index: int, action: str) -> str:
    suffix = action.rsplit(".", 1)[-1].replace("_", "-")
    return f"s{index:02d}-{suffix}"


def _expect_for(action: Mapping[str, Any]) -> dict[str, Any] | None:
    name = action.get("target_name")
    parameters = action.get("parameters") or {}
    kind = action["action"]
    if kind == "unity.object.create_primitive":
        return {"objects": [parameters.get("name") or name]}
    if kind == "unity.object.rename":
        return {"objects": [parameters.get("name")]}
    if kind == "unity.object.delete":
        return {"objects": []}
    return None


def case_to_template(
    snapshot: CaseSnapshot,
    *,
    template_id: str | None = None,
    title: str = "",
    goal: str = "",
    scene_path: str | None = None,
    current: Mapping[str, Any] | None = None,
    plan: Mapping[str, Any] | None = None,
    max_steps: int | None = None,
) -> dict[str, Any]:
    """把反推出来的动作序列落成模板；模板过不了 schema 校验就直接报错，不产半成品。"""

    resolved_id = template_id or f"unity.case-{snapshot.digest[:8]}.v1"
    if not _TEMPLATE_ID_PATTERN.match(resolved_id):
        raise PlatformError(
            "INVALID_ARGUMENT",
            "模板 id 只允许小写字母、数字与 . _ -，且以字母开头。",
            details=[{"code": "TEMPLATE_ID_INVALID", "field": "template_id", "message": resolved_id}],
        )

    built = plan or plan_from_case(snapshot, current)
    actions: Sequence[Mapping[str, Any]] = built["actions"]
    if not actions:
        raise PlatformError(
            "PRECONDITION_FAILED",
            "这个案例不需要任何白名单动作（或全部表达不了），没有可执行的制作路径。",
            details=[{"code": "CASE_NO_ACTIONS", "field": "actions", "message": "; ".join(built["gaps"][:5])}],
        )

    unknown = sorted({action["action"] for action in actions} - KNOWN_ACTIONS)
    if unknown:
        raise PlatformError(
            "INVALID_ARGUMENT",
            "反推出的动作不在模板 schema 允许范围内；先扩动作面再生成模板。",
            details=[{"code": "ACTION_NOT_IN_SCHEMA", "field": "action", "message": ", ".join(unknown)}],
        )

    resolved_scene = scene_path or snapshot.scene_path
    if not resolved_scene:
        raise PlatformError(
            "PRECONDITION_FAILED",
            "案例没有已保存的场景路径；生成的模板无法声明 resources.scene。",
            details=[{"code": "CASE_SCENE_UNSAVED", "field": "scene_path", "message": "empty"}],
        )

    steps: list[dict[str, Any]] = []
    created_names: list[str] = []
    used_actions: set[str] = set()
    previous_step_id: str | None = None
    for index, action in enumerate(actions):
        step_id = _step_id(index, action["action"])
        parameters = dict(action.get("parameters") or {})
        step: dict[str, Any] = {
            "step_id": step_id,
            "action": action["action"],
            "target": action.get("target_name"),
            "parameters": parameters,
        }
        expect = _expect_for(action)
        if expect:
            step["expect"] = expect
        if previous_step_id:
            step["depends_on"] = [previous_step_id]
        steps.append(step)
        previous_step_id = step_id
        used_actions.add(action["action"])
        if action["action"] == "unity.object.create_primitive":
            created_names.append(str(parameters.get("name") or action.get("target_name") or ""))

    steps.append(
        {
            "step_id": _step_id(len(steps), "unity.scene.save"),
            "action": "unity.scene.save",
            "target": None,
            "parameters": {"scene_path": resolved_scene},
            "expect": {"scene_saved": True},
            "depends_on": [previous_step_id] if previous_step_id else [],
        }
    )
    used_actions.add("unity.scene.save")

    constraints = [
        "只在隔离副本工程内执行，不碰案例原工程",
        "只使用白名单内的 unity 动作",
        "动作序列由案例快照反推，不是把源文件搬过来",
        f"案例快照 digest：{snapshot.digest[:16]}",
    ]
    for gap in built["gaps"][:5]:
        constraints.append(f"未能表达：{gap}"[:300])

    acceptance: list[dict[str, Any]] = []
    if created_names:
        acceptance.append({"kind": "objects_present", "objects": created_names})
    acceptance.append({"kind": "scene_saved"})

    resolved_title = title or f"复刻案例 {snapshot.case_id}"
    resolved_goal = goal or (
        "按案例快照反推出的动作序列，在干净场景中重建同样的对象、变换与组件，并保存场景。"
    )
    step_budget = len(steps)
    template = {
        "template_id": resolved_id,
        "version": 1,
        "app_family": "unity",
        "title": resolved_title[:120],
        "goal": resolved_goal[:1000],
        "constraints": [item[:300] for item in constraints][:20],
        "resources": {"scene": resolved_scene},
        "teaching": {
            "recipe": "recipe-transform-v1",
            "must_use": sorted(used_actions),
            "notes": "由案例源反推生成；未表达的状态差异记在 constraints 里，不隐藏。",
        },
        "acceptance": acceptance,
        "budget": {
            "max_steps": max_steps or step_budget,
            "max_tool_calls": min(200, 4 * step_budget + 8),
            "max_retries": 1,
            "max_seconds": 180,
        },
        "steps": steps,
    }

    validate_template(template)
    return template


def describe_case(snapshot: CaseSnapshot) -> dict[str, Any]:
    """给教师看的摘要：这个案例里有什么、能不能整套复刻。"""

    plan = plan_from_case(snapshot)
    summary = {
        "case_id": snapshot.case_id,
        "scene_path": snapshot.scene_path,
        "object_count": len(snapshot.objects),
        "objects": [
            {
                "name": item.get("name"),
                "primitive": item.get("primitive") or None,
                "components": list(item.get("components") or ()),
                "position": item.get("position"),
                "rotation_euler": item.get("rotation_euler"),
                "scale": item.get("scale"),
                "parent": item.get("parent") or None,
                "material": item.get("material"),
            }
            for item in snapshot.objects
        ],
        "plan": {
            "action_count": len(plan["actions"]),
            "actions": [action["action"] for action in plan["actions"]],
            "gaps": plan["gaps"],
            "expressible": plan["expressible"],
            "coverage": plan["coverage"],
            "unsupported_objects": plan["unsupported_objects"],
        },
    }
    return summary


def iter_actions(plan: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    for action in plan.get("actions") or ():
        yield action
