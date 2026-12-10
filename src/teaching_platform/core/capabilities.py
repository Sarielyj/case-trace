from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Capability:
    action_id: str
    app_family: str
    app_version: str
    modes: frozenset[str]
    authorized: bool
    status: str = "supported"


class CapabilityRegistry:
    def __init__(self, capabilities: list[Capability] | None = None) -> None:
        self._capabilities: dict[tuple[str, str, str], Capability] = {}
        for capability in capabilities or []:
            self.register(capability)

    def register(self, capability: Capability) -> None:
        key = (capability.app_family, capability.app_version, capability.action_id)
        if key in self._capabilities:
            raise ValueError(f"能力重复登记：{capability.action_id}")
        self._capabilities[key] = capability

    def check(
        self, action_id: str, app_family: str, app_version: str, required_modes: set[str]
    ) -> tuple[bool, str]:
        family_matches = [
            capability
            for (family, _version, action), capability in self._capabilities.items()
            if family == app_family and action == action_id
        ]
        if not family_matches:
            return False, "capability_missing"
        capability = next(
            (item for item in family_matches if item.app_version == app_version), None
        )
        if capability is None:
            return False, "version_mismatch"
        if not capability.authorized:
            return False, "permission_denied"
        if capability.status != "supported":
            return False, "unsupported"
        if not required_modes.issubset(capability.modes):
            return False, "mode_missing"
        return True, "supported"
