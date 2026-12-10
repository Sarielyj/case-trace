from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ExecutionContext:
    """向适配器传递协作式取消信号。"""

    cancelled: threading.Event = field(default_factory=threading.Event)
    dispatch_rejected: bool = False


class Adapter(Protocol):
    app_family: str

    def execute(
        self, task_id: str, segment_id: str, plan: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]: ...

    def validate_steps(self, task_id: str, steps: list[dict[str, Any]]) -> None: ...

    def simulate(self, sample_id: str) -> dict[str, Any]: ...
