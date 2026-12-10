from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ConnectionCandidate:
    candidate_id: str
    app_family: str
    version: str
    capabilities: frozenset[str]
    healthy: bool
    priority: int = 0
    source: str = "project_adapter"
    authorized: bool = True
    docs_valid: bool = True
    configuration: dict[str, Any] = field(default_factory=dict)
    credential_ref: str | None = None


class Connector:
    """连接传输契约；具体软件连接在后续适配阶段实现。"""

    def health_check(self) -> bool:
        raise NotImplementedError

    def handshake(self) -> dict[str, Any]:
        raise NotImplementedError
