from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from teaching_platform.core.orchestrator import Orchestrator
from teaching_platform.core.recovery import APPLIED
from teaching_platform.core.templates import load_template

BUNDLE_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = BUNDLE_ROOT / "templates" / "unity" / "recover-after-unknown.json"
SCENE = "Assets/Scenes/SampleScene.unity"
ACTIONS = {
    "unity.object.create_primitive",
    "unity.transform.set",
    "unity.scene.save",
    "unity.scene.reopen",
}

KIND_BY_ACTION = {
    "unity.object.create_primitive": "created",
    "unity.transform.set": "transformed",
    "unity.scene.save": "scene_saved",
    "unity.scene.reopen": "scene_reopened",
}


def _template() -> dict[str, Any]:
    return load_template(TEMPLATE)


class _Executor:
    """按真实语义推进的替身：创建真的产生新对象，移动真的改位置。"""

    def __init__(self, *, epochs: list[int] | None = None, seed: int = 0) -> None:
        self.applied: list[dict[str, Any]] = []
        self.windows: list[int] = []
        self.timeouts: list[float | None] = []
        self.entries: list[dict[str, Any]] = []
        self._epochs = list(epochs or [])
        self._epoch = 7
        self._sequence = 0
        self._objects: list[dict[str, Any]] = []
        self._dirty = False
        # 真实项目里变更日志早已有历史；用 seed 模拟"运行前已有 N 条"。
        self._sequence = int(seed)

    # ---------------------------------------------------------------- 编排器接口
    def apply(
        self,
        action: str,
        *,
        target_name: str | None,
        parameters: dict[str, Any],
        action_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.applied.append({"action": action, "action_id": action_id, "parameters": dict(parameters)})
        self.timeouts.append(timeout)
        if action == "unity.object.create_primitive":
            self._objects.append(
                {
                    "name": parameters.get("name"),
                    "global_id": f"gid-{len(self._objects) + 1}",
                    "position": list(parameters.get("position") or [0.0, 0.0, 0.0]),
                    "components": ["MeshFilter"],
                }
            )
            self._dirty = True
        elif action == "unity.transform.set":
            for item in self._objects:
                if item["name"] == target_name:
                    item["position"] = list(parameters.get("position") or item["position"])
            self._dirty = True
        elif action == "unity.scene.save":
            self._dirty = False
        self._push_change(action, target_name or (parameters.get("name") or ""), action_id)
        return {"success": True, "action_id": action_id, "action": action, "created": True, "event_received": True}

    def read_state(self) -> dict[str, Any]:
        return {
            "active_scene": SCENE,
            "is_dirty": self._dirty,
            "objects": [dict(item) for item in self._objects],
        }

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        self.windows.append(int(after_sequence))
        if self._epochs:
            self._epoch = self._epochs.pop(0)
        pending = [item for item in self.entries if int(item["sequence"]) > int(after_sequence)]
        return {
            "epoch": self._epoch,
            "first_sequence": pending[0]["sequence"] if pending else None,
            "last_sequence": self._sequence,
            "count": len(pending),
            "dropped": 0,
            "entries": pending,
        }

    # ---------------------------------------------------------------- 内部
    def _push_change(self, action: str, name: str, action_id: str) -> None:
        self._sequence += 1
        self.entries.append(
            {
                "sequence": self._sequence,
                "epoch": self._epoch,
                "kind": KIND_BY_ACTION.get(action, "properties_changed"),
                "object_name": name,
                "global_id": None,
                "action_id": action_id,
                "at_unix_ms": int(time.time() * 1000),
            }
        )


def test_first_step_starts_from_baseline_sequence_not_zero() -> None:
    executor = _Executor(seed=5)
    report = Orchestrator(executor).execute_template(_template(), run_id="p4-window", available_actions=ACTIONS)

    assert report["status"] == "passed", report["steps"]
    assert executor.windows[0] == 0, "基线读取仍是全量"
    assert executor.windows[1] == 5, f"步骤窗口退化到全量历史：{executor.windows}"


def test_change_log_epoch_change_is_reported_as_a_gap() -> None:
    executor = _Executor(epochs=[7, 8, 8, 8])
    report = Orchestrator(executor).execute_template(_template(), run_id="p4-epoch", available_actions=ACTIONS)

    gaps = [gap for step in report["steps"] for gap in step["gaps"]]
    assert any(gap.startswith("collector_epoch_changed:7->8") for gap in gaps), gaps
    # 缓冲区累计淘汰不是本次窗口丢失，不应被当成缺口。
    assert not any(gap.startswith("collector_dropped") for gap in gaps), gaps


def test_change_event_late_is_not_raised_by_clock_domain_mismatch() -> None:
    executor = _Executor()
    report = Orchestrator(executor, clock=lambda: 5.0, wall_clock=lambda: time.time()).execute_template(
        _template(), run_id="p4-clock", available_actions=ACTIONS
    )

    gaps = [gap for step in report["steps"] for gap in step["gaps"]]
    assert "change_event_late" not in gaps, gaps
    assert all(step["verdict"] == APPLIED for step in report["steps"]), report["steps"]


def test_executor_receives_remaining_seconds_as_deadline() -> None:
    template = _template()
    template["budget"]["max_seconds"] = 30
    executor = _Executor()
    Orchestrator(executor).execute_template(template, run_id="p4-deadline", available_actions=ACTIONS)

    assert executor.timeouts and all(item is not None and 0 < item <= 30 for item in executor.timeouts), executor.timeouts
