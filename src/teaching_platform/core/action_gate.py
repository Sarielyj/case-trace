from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

from .errors import PlatformError

# 契约 v0.2 里的六个动作 + v0.3 的三个状态动作，是本阶段唯一允许触达真实软件的写入面。
ACTION_CREATE = "unity.object.create_primitive"
ACTION_RENAME = "unity.object.rename"
ACTION_TRANSFORM = "unity.transform.set"
ACTION_COMPONENT = "unity.component.add"
ACTION_SCENE_SAVE = "unity.scene.save"
ACTION_SCENE_REOPEN = "unity.scene.reopen"
ACTION_DELETE = "unity.object.delete"
ACTION_REPARENT = "unity.hierarchy.reparent"
ACTION_MATERIAL = "unity.material.set"

#: 动作 → 是否需要绑定一个具体对象（创建与场景动作不需要）。
ALLOWED_LOCAL_ACTIONS: dict[str, bool] = {
    ACTION_CREATE: False,
    ACTION_RENAME: True,
    ACTION_TRANSFORM: True,
    ACTION_COMPONENT: True,
    ACTION_SCENE_SAVE: False,
    ACTION_SCENE_REOPEN: False,
    ACTION_DELETE: True,
    ACTION_REPARENT: True,
    ACTION_MATERIAL: True,
}

#: 场景动作只允许指向已保存的场景资源，避免命中未命名场景。
SCENE_ACTIONS = frozenset({ACTION_SCENE_SAVE, ACTION_SCENE_REOPEN})


@dataclass(frozen=True)
class LocalActionGrant:
    """一次性本地写入授权。

    ``actions`` 与 ``targets`` 都是显式白名单：调用方必须同时命中动作与对象，
    授权才会被消耗。``targets`` 为空表示该授权不绑定对象（创建、保存、重开）。
    """

    project_root: str
    actions: frozenset[str]
    targets: frozenset[str] = frozenset()
    scene_path: str | None = None
    remaining_uses: int = 1
    origin: str = "manual"
    note: str = ""

    @classmethod
    def single(
        cls,
        *,
        project_root: str,
        action: str,
        target_name: str | None = None,
        scene_path: str | None = None,
        origin: str = "manual",
        note: str = "",
    ) -> "LocalActionGrant":
        return cls(
            project_root=project_root,
            actions=frozenset({action}),
            targets=frozenset({target_name}) if target_name else frozenset(),
            scene_path=scene_path,
            origin=origin,
            note=note,
        )

    @classmethod
    def batch(
        cls,
        *,
        project_root: str,
        actions: frozenset[str] | set[str],
        targets: frozenset[str] | set[str] = frozenset(),
        scene_path: str | None = None,
        uses: int = 1,
        origin: str = "manual",
        note: str = "",
    ) -> "LocalActionGrant":
        """多动作授权：用于结构化模板一次运行内的连续动作，仍受动作/对象/场景白名单约束。"""

        if uses < 1:
            raise PlatformError("INVALID_ARGUMENT", "本地动作授权的可用次数必须为正；未开始执行。")
        return cls(
            project_root=project_root,
            actions=frozenset(actions),
            targets=frozenset(targets),
            scene_path=scene_path,
            remaining_uses=uses,
            origin=origin,
            note=note,
        )

    def remains_unused(self) -> bool:
        return self.remaining_uses > 0


class ActionGate:
    """默认仅许可明确标记为合成环境的适配器执行写入。"""

    def __init__(self, *, allow_synthetic_execution: bool = True) -> None:
        self.allow_synthetic_execution = allow_synthetic_execution

    def authorize(self, adapter: Any, task_id: str, steps: list[dict[str, Any]]) -> None:
        if self.allow_synthetic_execution and getattr(adapter, "simulation_only", False):
            return
        raise PlatformError(
            "AUTH_REQUIRED",
            "当前适配器没有可验证的本地写入授权；未开始执行。",
            side_effect_state="not_started",
            retry_policy="after_fix",
        )

    def authorize_local_action(
        self,
        grant: LocalActionGrant | None,
        *,
        project_root: str,
        action: str,
        target_name: str | None = None,
        scene_path: str | None = None,
    ) -> None:
        """校验并消耗一次本地写入授权。

        P3 起动作面从单一 Transform 扩展到六个契约动作；未知动作、对象越界、
        场景越界与重复使用都会在调用真实软件之前被拒绝。
        """

        if action not in ALLOWED_LOCAL_ACTIONS:
            raise _rejected("动作不在本地白名单内；未开始执行。", action=action)
        if grant is None or not grant.remains_unused():
            raise PlatformError(
                "AUTH_REQUIRED",
                "本地动作授权缺失、范围不匹配或已经使用；未开始执行。",
                side_effect_state="not_started",
                retry_policy="after_fix",
            )
        if action not in grant.actions:
            raise _rejected("本地动作授权未覆盖该动作；未开始执行。", action=action)

        expected_root = _normalise(grant.project_root)
        actual_root = _normalise(project_root)
        if expected_root != actual_root:
            raise _rejected("本地动作授权指向另一个工程；未开始执行。", action=action)

        requires_target = ALLOWED_LOCAL_ACTIONS[action]
        if requires_target:
            if not target_name or target_name not in grant.targets:
                raise _rejected("本地动作授权未覆盖该对象；未开始执行。", action=action)
        elif target_name is not None and grant.targets and target_name not in grant.targets:
            raise _rejected("本地动作授权未覆盖该对象；未开始执行。", action=action)

        if action in SCENE_ACTIONS:
            if not scene_path or not grant.scene_path:
                raise _rejected("场景动作缺少已保存的场景路径；未开始执行。", action=action)
            if _normalise(grant.scene_path) != _normalise(scene_path):
                raise _rejected("本地动作授权指向另一个场景；未开始执行。", action=action)

        object.__setattr__(grant, "remaining_uses", grant.remaining_uses - 1)


def _normalise(path: str) -> str:
    return PureWindowsPath(path).as_posix().rstrip("/").casefold()


def _rejected(message: str, *, action: str) -> PlatformError:
    return PlatformError(
        "SCOPE_DENIED",
        message,
        details=[{"code": "LOCAL_ACTION_OUT_OF_SCOPE", "field": "action", "message": action}],
        side_effect_state="not_started",
        retry_policy="after_fix",
    )
