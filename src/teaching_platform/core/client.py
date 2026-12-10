from __future__ import annotations

from typing import Any

from .contracts import ContractRegistry


class ContractClient:
    """HTTP／MCP 宿主侧共用的出站请求与入站结果校验器。"""

    def __init__(self, registry: ContractRegistry) -> None:
        self.registry = registry

    def prepare_request(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.registry.validate_tool_request(tool_name, payload)
        return payload

    def parse_response(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.registry.validate_tool_response(tool_name, payload)
        return payload
