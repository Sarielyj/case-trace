from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path
from typing import Any

from .base import ExecutionContext
from ..core.capabilities import Capability
from ..core.errors import PlatformError


class FakeAdapter:
    """只处理合成样例，不调用 Unity 或其他制作软件。"""

    app_family = "simulation"
    simulation_only = True
    domain_actions = {
        "synthetic.three_d.position.set": "three_d_object",
        "synthetic.two_d.rectangle.resize": "two_d_primitive",
        "synthetic.image.layer.opacity.set": "image_layer",
        "synthetic.timeline.duration.set": "timeline_clip",
    }

    def __init__(self, samples: list[dict[str, Any]]) -> None:
        self._samples = {item["sample_id"]: copy.deepcopy(item) for item in samples}
        self.sample_ids = tuple(self._samples)
        self._task_samples: dict[tuple[str, str], dict[str, Any]] = {}
        self._state_lock = threading.RLock()
        self.side_effect_count = 0
        self.lose_next_write_receipt = False
        self.supported_recipes = {"recipe-transform-v1", "recipe-synthetic-domain-v1"}
        self.capabilities = [
            Capability(
                action_id="synthetic.sample.revision_increment",
                app_family="simulation",
                app_version="0.2",
                modes=frozenset({"simulate"}),
                authorized=True,
            )
        ]
        self.capabilities.extend(
            Capability(
                action_id=action_id,
                app_family="simulation",
                app_version="0.2",
                modes=frozenset({"simulate"}),
                authorized=True,
            )
            for action_id in self.domain_actions
        )

    @classmethod
    def from_project_samples(cls, project_root: Path | str) -> FakeAdapter:
        path = Path(project_root) / "contracts" / "p0-domain-samples.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(data["samples"])

    def simulate(self, sample_id: str) -> dict[str, Any]:
        if sample_id not in self._samples:
            raise KeyError(sample_id)
        before = copy.deepcopy(self._samples[sample_id])
        after = copy.deepcopy(before)
        after["revision"] = before["revision"] + 1
        return {
            "request": {"sample_id": sample_id, "operation": "synthetic_revision_increment"},
            "sample_id": sample_id,
            "domain": before["domain"],
            "status": "synthetic_simulation",
            "before": before,
            "execution": {"state": "succeeded", "adapter": "fake", "synthetic": True},
            "after": after,
            "verification": {"state": "pass", "checks": ["sample_identity", "revision_increment"]},
            "teaching_steps": [
                {"step_id": f"{sample_id}.step.entry", "action": "entry"},
                {"step_id": f"{sample_id}.step.target", "action": "target"},
                {"step_id": f"{sample_id}.step.interaction", "action": "interaction"},
                {"step_id": f"{sample_id}.step.commit", "action": "commit"},
                {"step_id": f"{sample_id}.step.result", "action": "result"},
            ],
            "recording_status": {"state": "not_started", "reason": "P1A 仅提供录制接口。"},
            "flow_order": [
                "request", "before", "execution", "after", "verification", "teaching", "recording"
            ],
            "validated_for_real_software": False,
            "tutorial_status": "not_verified",
        }

    def execute(
        self, task_id: str, segment_id: str, plan: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]:
        with self._state_lock:
            if context.cancelled.is_set():
                return {"state": "cancelled", "side_effect_state": "absent", "message": "合成片段在执行前停止。"}
            try:
                updates, observations = self._prepare_domain_steps(task_id, plan["steps"])
            except PlatformError as exc:
                return {"state": "failed", "side_effect_state": "absent", "message": exc.message}
            if context.cancelled.is_set():
                return {"state": "cancelled", "side_effect_state": "absent", "message": "合成片段在提交前停止。"}
            self._task_samples.update(updates)
            self.side_effect_count += 1
            if self.lose_next_write_receipt:
                self.lose_next_write_receipt = False
                return {
                    "state": "unknown",
                    "side_effect_state": "unknown",
                    "message": "合成写入已发生，但模拟回执丢失。",
                }
            return {
                "state": "succeeded",
                "side_effect_state": "present",
                "observations": observations,
                "message": "合成适配器已执行，不代表真实软件已执行。",
            }

    def validate_steps(self, task_id: str, steps: list[dict[str, Any]]) -> None:
        with self._state_lock:
            self._prepare_domain_steps(task_id, steps)

    def restore_completed_observation(self, task_id: str, observation: dict[str, Any]) -> None:
        if (
            observation.get("source_id") != "adapter.fake"
            or observation.get("phase") != "after"
            or observation.get("synthetic") is not True
        ):
            return
        sample_id = observation.get("sample_id")
        state = observation.get("data")
        sample = self._samples.get(sample_id)
        if (
            sample is None
            or not isinstance(state, dict)
            or state.get("sample_id") != sample_id
            or state.get("entity_id") != sample["entity_id"]
            or state.get("domain") != sample["domain"]
            or type(state.get("revision")) is not int
            or state["revision"] < sample["revision"]
        ):
            return
        with self._state_lock:
            self._task_samples[(task_id, sample_id)] = copy.deepcopy(state)

    def _prepare_domain_steps(
        self, task_id: str, steps: list[dict[str, Any]]
    ) -> tuple[dict[tuple[str, str], dict[str, Any]], list[dict[str, Any]]]:
        updates: dict[tuple[str, str], dict[str, Any]] = {}
        observations: list[dict[str, Any]] = []
        for step in steps:
            operation = step["operation"]
            action = operation["action"]
            if not action.startswith("synthetic."):
                if action == "unity.transform.set":
                    continue
                raise PlatformError("UNSUPPORTED_CAPABILITY", "该动作尚无合成实现，未执行。")
            if action not in self.domain_actions:
                raise PlatformError("UNSUPPORTED_CAPABILITY", "合成适配器未实现该领域动作。")
            params = operation["parameters"]
            sample_id = params["sample_id"]
            key = (task_id, sample_id)
            before = copy.deepcopy(updates.get(key, self._task_samples.get(key, self._samples.get(sample_id))))
            if before is None:
                raise PlatformError("TARGET_MISSING", "领域样例不存在。")
            if operation["target_logical_id"] != before["entity_id"]:
                raise PlatformError("PRECONDITION_FAILED", "目标不属于指定领域样例。")
            if before["domain"] != self.domain_actions[action]:
                raise PlatformError("UNSUPPORTED_CAPABILITY", "领域样例不支持该动作。")
            if params["expected_revision"] != before["revision"]:
                raise PlatformError("PRECONDITION_FAILED", "领域前态版本已变化，需先对账后重新规划。")
            after = copy.deepcopy(before)
            ext = after["domain_extension"]
            if action == "synthetic.three_d.position.set":
                if params["position_unit"] != ext["transform"]["position"]["unit"]:
                    raise PlatformError("PRECONDITION_FAILED", "三维位置单位与前态不匹配。")
                ext["transform"]["position"]["value"] = copy.deepcopy(params["position"])
                value_matches = ext["transform"]["position"]["value"] == params["position"]
            elif action == "synthetic.two_d.rectangle.resize":
                if params["coordinate_unit"] != ext["coordinate_unit"]:
                    raise PlatformError("PRECONDITION_FAILED", "二维坐标单位与前态不匹配。")
                x, y = ext["vertices"][0]
                width, height = params["width"], params["height"]
                ext["vertices"] = [[x, y], [x + width, y], [x + width, y + height], [x, y + height]]
                value_matches = (
                    ext["vertices"][1][0] - ext["vertices"][0][0] == width
                    and ext["vertices"][2][1] - ext["vertices"][1][1] == height
                )
            elif action == "synthetic.image.layer.opacity.set":
                layers = [layer for layer in ext["layers"] if layer["layer_id"] == params["layer_id"]]
                if len(layers) != 1:
                    raise PlatformError("TARGET_MISSING", "指定图层不存在或不唯一。")
                layers[0]["opacity"] = params["opacity"]
                value_matches = layers[0]["opacity"] == params["opacity"]
            else:
                timebase = after["timebase"]
                if timebase["unit"] != "s" or ext["time_unit"] != "s":
                    raise PlatformError("PRECONDITION_FAILED", "时间线前态不是秒与帧的约定时间基。")
                ext["duration_frames"] = params["duration_frames"]
                ext["duration"] = params["duration_frames"] * timebase["frame_rate_den"] / timebase["frame_rate_num"]
                value_matches = round(ext["duration"] * timebase["frame_rate_num"] / timebase["frame_rate_den"]) == params["duration_frames"]
            after["revision"] += 1
            checks = {
                "identity_preserved": after["entity_id"] == before["entity_id"],
                "revision_incremented": after["revision"] == before["revision"] + 1,
                "requested_value_read_back": value_matches,
                "dependencies_preserved": after["dependencies"] == before["dependencies"],
            }
            if not all(checks.values()):
                raise PlatformError("PRECONDITION_FAILED", "合成后态检查失败，未提交领域变更。")
            updates[key] = after
            phases = {
                "request": copy.deepcopy(operation),
                "before": before,
                "execution": {"state": "succeeded", "adapter": "fake", "synthetic": True},
                "after": after,
                "verification": {"state": "pass", "scope": "synthetic", "checks": checks},
                "teaching": {"steps": [
                    {"step_id": step["step_id"] + "." + phase, "plan_step_id": step["step_id"], "action": phase}
                    for phase in ("entry", "target", "interaction", "commit", "result")
                ]},
                "recording": {
                    "state": "not_started", "reason": "P1A 合成验证未启动媒体采集。",
                    "validated_for_real_software": False, "tutorial_status": "not_verified",
                },
            }
            for phase, data in phases.items():
                observations.append({
                    "source_id": "adapter.fake", "captured_at_ms": time.time_ns() // 1_000_000,
                    "step_id": step["step_id"], "sample_id": sample_id, "domain": before["domain"],
                    "phase": phase, "synthetic": True, "data": data,
                })
        return updates, observations

    def supports_recipe(self, recipe_id: str | None) -> bool:
        return recipe_id is None or recipe_id in self.supported_recipes
