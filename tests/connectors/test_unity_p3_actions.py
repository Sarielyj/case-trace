"""P3 实机脚本的离线回归：用假 Unity 覆盖动作链、丢回执、幂等重试与检查点恢复。"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run_unity_p3_actions.py"

spec = importlib.util.spec_from_file_location("run_unity_p3_actions", SCRIPT)
assert spec and spec.loader
p3 = importlib.util.module_from_spec(spec)
sys.modules["run_unity_p3_actions"] = p3
spec.loader.exec_module(p3)


class FakeUnity:
    """最小可用的假 Unity：状态机 + 变更日志 + 动作窗口。"""

    def __init__(self, *, duplicate_on_retry: bool = False) -> None:
        self.scene_file: Any = None
        self.scene_path = "Assets/Scenes/SampleScene.unity"
        self.epoch = 1
        self.sequence = 0
        self.dropped = 0
        self.entries: list[dict[str, Any]] = []
        self.objects: dict[str, dict[str, Any]] = {
            "P2Target": self._object("P2Target", [0.0, 0.0, 0.0], "cube"),
            "P2Sentinel": self._object("P2Sentinel", [5.0, 0.0, 0.0], "sphere"),
        }
        self.is_dirty = False
        self.duplicate_on_retry = duplicate_on_retry
        self.extra_objects: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @staticmethod
    def _object(name: str, position: list[float], primitive: str) -> dict[str, Any]:
        return {
            "name": name,
            "path": name,
            "global_id": f"gid-{name}",
            "parent": "",
            "position": list(position),
            "rotation_euler": [0.0, 0.0, 0.0],
            "scale": [1.0, 1.0, 1.0],
            "primitive": primitive,
            "active": True,
            "components": ["Transform"],
        }

    # ------------------------------------------------------------------ 载荷
    def scene(self) -> dict[str, Any]:
        return {
            "active_scene": self.scene_path,
            "is_dirty": self.is_dirty,
            "inspector_open": False,
            "root_count": len(self.objects) + len(self.extra_objects),
            "objects": [dict(item) for item in self.objects.values()]
            + [dict(item) for item in self.extra_objects],
        }

    def _entry(self, kind: str, name: str, action_id: str, previous: str = "") -> None:
        self.sequence += 1
        self.entries.append(
            {
                "sequence": self.sequence,
                "epoch": self.epoch,
                "kind": kind,
                "object_name": name,
                "global_id": f"gid-{name}",
                "properties": [],
                "previous_value": previous,
                "action_id": action_id,
                "at_unix_ms": int(time.time() * 1000),
                "source": "object_change_events",
            }
        )

    def collect(self, after: int) -> dict[str, Any]:
        entries = [dict(item) for item in self.entries if item["sequence"] > after]
        return {
            "success": True,
            "data": {
                "epoch": self.epoch,
                "requested_after_sequence": after,
                "first_sequence": entries[0]["sequence"] if entries else None,
                "last_sequence": entries[-1]["sequence"] if entries else None,
                "count": len(entries),
                "dropped": self.dropped,
                "entries": entries,
                "windows": [],
                "collected_at_ms": int(time.time() * 1000),
            },
        }

    # ------------------------------------------------------------------ 工具
    async def call(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool_name, dict(arguments)))
        if tool_name == "teaching_read_scene":
            return {"success": True, "data": self.scene()}
        if tool_name == "teaching_collect_changes":
            return self.collect(int(arguments.get("after_sequence") or 0))
        if tool_name == "teaching_apply_action":
            return self.apply(arguments)
        if tool_name == "execute_code":
            ghost_name = next((name for name in self.objects if name.startswith("P3Ghost")), None)
            ghost = self.objects.get(ghost_name) if ghost_name else None
            if ghost is not None:
                ghost["position"] = [4.0, 4.0, 4.0]
                self._entry("transformed", ghost_name, "")
                self.is_dirty = True
            return {"success": True, "data": {"result": "moved"}}
        return {"success": False, "error": "UNKNOWN_TOOL"}

    def apply(self, arguments: dict[str, Any]) -> dict[str, Any]:
        action = str(arguments.get("action") or "")
        action_id = str(arguments.get("action_id") or "")
        target = str(arguments.get("target_name") or "")
        if action == "unity.object.create_primitive":
            name = str(arguments.get("name") or "")
            if name in self.objects and not self.duplicate_on_retry:
                return {"success": True, "data": {"success": True, "applied": False, "created": False, "reconciled": True}}
            if name in self.objects and self.duplicate_on_retry:
                position = [float(arguments.get(axis) or 0.0) for axis in ("x", "y", "z")]
                self.extra_objects.append(self._object(name, position, str(arguments.get("primitive") or "cube")))
                self._entry("created", name, action_id)
                self.is_dirty = True
                return {"success": True, "data": {"success": True, "applied": True, "created": True, "reconciled": False}}
            position = [float(arguments.get(axis) or 0.0) for axis in ("x", "y", "z")]
            self.objects[name] = self._object(name, position, str(arguments.get("primitive") or "cube"))
            self._entry("created", name, action_id)
            self.is_dirty = True
            return {"success": True, "data": {"success": True, "applied": True, "created": True, "reconciled": False}}
        if action == "unity.object.rename":
            new_name = str(arguments.get("name") or "")
            item = self.objects.pop(target)
            item["name"] = new_name
            item["path"] = new_name
            self.objects[new_name] = item
            self._entry("renamed", new_name, action_id, previous=target)
            self.is_dirty = True
            return {"success": True, "data": {"success": True, "applied": True, "created": False, "reconciled": False}}
        if action == "unity.transform.set":
            item = self.objects[target]
            item["position"] = [float(arguments.get(axis) or 0.0) for axis in ("x", "y", "z")]
            self._entry("transformed", target, action_id)
            self.is_dirty = True
            return {"success": True, "data": {"success": True, "applied": True, "event_received": True}}
        if action == "unity.component.add":
            item = self.objects[target]
            component = str(arguments.get("component_type") or "")
            if component in item["components"]:
                return {"success": True, "data": {"success": True, "applied": False, "reconciled": True}}
            item["components"].append(component)
            self._entry("structure_changed", target, action_id)
            self.is_dirty = True
            return {"success": True, "data": {"success": True, "applied": True, "created": True}}
        if action == "unity.scene.save":
            self.is_dirty = False
            if self.scene_file is not None:
                text = self.scene_file.read_text(encoding="utf-8") + "saved\n"
                self.scene_file.write_text(text, encoding="utf-8")
            return {"success": True, "data": {"success": True, "applied": True, "saved": True}}
        return {"success": False, "error": "UNSUPPORTED_ACTION"}


class FakeConnector:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def inspect(self) -> dict[str, Any]:
        return self.state


def _preflight(*, editor_state: dict[str, Any] | None = None, project_root: str = "") -> dict[str, Any]:
    settled = {
        "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
        "assets": {"is_updating": False, "external_changes_dirty": False},
    }
    return {
        "status": "ready",
        "editor_state": editor_state if editor_state is not None else settled,
        "instance": {"id": "unity-p2-action@fake"},
        "scene": {"path": "Assets/Scenes/SampleScene.unity"},
        "project_root": project_root,
    }


def _runner(tmp_path: Path, unity: FakeUnity, preflight: dict[str, Any] | None = None) -> Any:
    original = tmp_path / "original"
    (original / "Assets" / "Scenes").mkdir(parents=True)
    (original / "Assets" / "Scenes" / "SampleScene.unity").write_text("scene", encoding="utf-8")
    unity_root = tmp_path / "unity"
    (unity_root / "Assets" / "Scenes").mkdir(parents=True)
    scene_file = unity_root / "Assets" / "Scenes" / "SampleScene.unity"
    scene_file.write_text("scene\n", encoding="utf-8")
    unity.scene_file = scene_file
    return p3.P3Runner(
        project_root=ROOT,
        evidence_path=tmp_path / "evidence.sqlite3",
        run_id="p3-test",
        connector_factory=lambda candidate: FakeConnector(preflight or _preflight(project_root=str(unity_root))),
        client_factory=lambda candidate, instance_id: unity,
        original_root=str(original),
        unity_root=str(unity_root),
    )


def test_runner_completes_action_chain_lost_receipt_and_restore(tmp_path: Path) -> None:
    unity = FakeUnity()
    runner = _runner(tmp_path, unity)

    import asyncio

    report = asyncio.run(runner.run())

    assert report["status"] == "passed", json.dumps(report, ensure_ascii=False)
    assert report["failed_checks"] == []
    for name in (
        "action_applied:create",
        "action_applied:rename",
        "action_applied:transform",
        "action_applied:component",
        "action_applied:save",
        "action_attributed:create",
        "action_attributed:rename",
        "lost_receipt_not_marked_missing",
        "lost_receipt_requires_no_retry",
        "retry_did_not_duplicate",
        "retry_reported_reconciled",
        "out_of_band_change_flagged",
        "restore_matches_checkpoint",
        "sequence_gap_marked",
        "original_project_untouched",
    ):
        assert report["checks"][name] is True, name

    stages = [row["stage"] for row in p3.EvidenceStore(tmp_path / "evidence.sqlite3").list_action("p3-test")]
    assert stages[0] == "preflight"
    assert "checkpoint_pre_action" in stages
    assert "restore_verification" in stages
    assert stages[-1] == "runner_report"


def test_runner_marks_failed_checks_when_retry_duplicates(tmp_path: Path) -> None:
    unity = FakeUnity(duplicate_on_retry=True)
    runner = _runner(tmp_path, unity)

    import asyncio

    report = asyncio.run(runner.run())

    assert report["status"] == "failed"
    assert "retry_did_not_duplicate" in report["failed_checks"]


def test_runner_refuses_to_start_when_editor_has_unsettled_changes(tmp_path: Path) -> None:
    unity = FakeUnity()
    unsettled = {
        "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
        "assets": {"is_updating": False, "external_changes_dirty": True},
    }
    runner = _runner(tmp_path, unity, preflight=_preflight(editor_state=unsettled))

    import asyncio

    report = asyncio.run(runner.run())

    assert report["status"] == "failed"
    assert "未结算" in report["error"]
    assert unity.calls == []
    stages = [row["stage"] for row in p3.EvidenceStore(tmp_path / "evidence.sqlite3").list_action("p3-test")]
    assert stages == ["preflight", "runner_failure", "runner_report"]


def test_epoch_change_is_reported_as_a_log_gap(tmp_path: Path) -> None:
    runner = _runner(tmp_path, FakeUnity())

    assert runner._note_epoch({"epoch": runner.epoch}, "a1") == []
    assert runner._note_epoch({"epoch": runner.epoch + 1}, "a2") == [
        f"collector_epoch_changed:{runner.epoch - 1}->{runner.epoch}"
    ]
    assert runner.epoch_changes == 1
