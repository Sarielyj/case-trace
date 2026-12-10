from __future__ import annotations

from typing import Any, Callable

from .base import ExecutionContext
from ..core.capabilities import Capability
from ..core.errors import PlatformError

_READ_ONLY_MESSAGE = (
    "Unity 适配器当前处于 P1B 只读接入阶段：可以核对编辑器身份、工程与场景状态，"
    "但不执行任何写入。待 P3 扩展动作与恢复阶段再按授权开启受限写入。"
)


class UnityReadOnlyAdapter:
    """把 Unity 只读连接接入统一适配器注册表。

    该适配器不持有写入凭据，``write_enabled`` 恒为 False；``describe()`` 走连接探针，
    状态不明时同样拒绝写入，避免把"没连上"当成"没事"。
    """

    app_family = "unity"
    simulation_only = False
    read_only = True
    write_enabled = False
    supported_recipes: frozenset[str] = frozenset()

    def __init__(
        self,
        probe: Callable[[], dict[str, Any]],
        *,
        candidate_id: str,
        expected_version: str,
        expected_project_root: str,
    ) -> None:
        self._probe = probe
        self.candidate_id = candidate_id
        self.expected_version = expected_version
        self.expected_project_root = expected_project_root
        # 只读阶段不登记可执行动作：能力表中每一项都会在 check() 时被判为不可执行。
        self.capabilities: list[Capability] = [
            Capability(
                action_id=action_id,
                app_family="unity",
                app_version=expected_version,
                modes=frozenset({"production"}),
                authorized=False,
                status="experimental",
            )
            for action_id in (
                "unity.object.create_primitive",
                "unity.object.rename",
                "unity.transform.set",
                "unity.component.add",
                "unity.scene.save",
                "unity.scene.reopen",
                "unity.object.delete",
                "unity.hierarchy.reparent",
                "unity.material.set",
            )
        ]

    def describe(self) -> dict[str, Any]:
        """返回只读能力结论；任何异常都退化为"状态不明"。"""
        try:
            return self._probe()
        except Exception as exc:  # pragma: no cover - 探针自身已兜底，这里防第三方实现
            return {
                "app_family": "unity",
                "candidate_id": self.candidate_id,
                "status": "unknown",
                "connected": False,
                "bound": False,
                "identity_verified": False,
                "read_only": True,
                "write_gate": {
                    "allowed": False,
                    "code": "NOT_READY",
                    "message": f"只读探针失败：{type(exc).__name__}",
                },
                "capabilities": [],
                "issues": [
                    {
                        "code": "UNITY_DISCONNECTED",
                        "field": None,
                        "message": f"只读探针失败：{type(exc).__name__}: {exc}",
                    }
                ],
            }

    def write_refusal(self) -> PlatformError:
        """写入被拒绝时返回带状态证据的错误，避免把只读阶段伪装成能力缺失。

        只读阶段的拒绝理由与连接状态无关（连上也不写），因此不触发探针：
        这样拒绝结论是确定的，不会因为编辑器离线或超时变成另一种错误码。
        """
        if self.read_only:
            return PlatformError(
                "SCOPE_DENIED",
                _READ_ONLY_MESSAGE,
                side_effect_state="not_started",
                retry_policy="after_fix",
                details=[
                    {
                        "code": "UNITY_WRITE_READ_ONLY_STAGE",
                        "field": "write",
                        "message": _READ_ONLY_MESSAGE,
                    }
                ],
            )
        readiness = self.describe()
        gate = readiness.get("write_gate") if isinstance(readiness.get("write_gate"), dict) else {}
        code = str(gate.get("code") or "SCOPE_DENIED")
        if code not in {"SCOPE_DENIED", "NOT_READY", "DISCONNECTED", "VERSION_MISMATCH"}:
            code = "SCOPE_DENIED"
        details = [
            {"code": str(item.get("code")), "field": item.get("field"), "message": str(item.get("message"))}
            for item in readiness.get("issues", [])
            if isinstance(item, dict) and item.get("code")
        ]
        return PlatformError(
            code,
            _READ_ONLY_MESSAGE if code == "SCOPE_DENIED" else str(gate.get("message") or _READ_ONLY_MESSAGE),
            side_effect_state="not_started",
            retry_policy="after_fix",
            details=details,
        )

    def supports_recipe(self, recipe_id: str | None) -> bool:
        # 只读阶段不接受任何生产配方；写成"支持"会让执行器误以为可以产出证据。
        return False

    def validate_steps(self, task_id: str, steps: list[dict[str, Any]]) -> None:
        raise self.write_refusal()

    def execute(
        self, task_id: str, segment_id: str, plan: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]:
        return {
            "state": "failed",
            "side_effect_state": "absent",
            "message": _READ_ONLY_MESSAGE,
        }

    def simulate(self, sample_id: str) -> dict[str, Any]:
        raise PlatformError(
            "UNSUPPORTED_CAPABILITY",
            "Unity 适配器没有合成样例；合成验证请使用模拟适配器。",
            side_effect_state="not_started",
            retry_policy="after_fix",
        )
