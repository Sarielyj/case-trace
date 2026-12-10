"""P6 实机预演：用真实 GUI 跑一条完整配方，并留下可分步回看的证据。

这条脚本回答的是 P6 的核心问题：**界面路径能不能替代 API 路径**。
它不用 `run_template`（那走插件 API），而是把 `step_runner.run_recipe` 接到
`GuiExecutor` 上加一个只读观察者——动作靠点/敲，判定靠读回。

制作模式按步骤读取 Unity 修改事件和场景差分，实际结果不符合预期时停止并保存复核画面。
教学验收可通过 --full-frame-evidence 启用逐子动作取帧。

用法（在 `开发工程` 目录，Unity 已就绪且不在前台）：
    .venv/Scripts/python.exe scripts/run_unity_recipe.py --unity-instance <Name@hash> --expected-project-root <工程路径>
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import re
import sys
import threading
import time
import uuid
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
if str(BUNDLE_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(BUNDLE_ROOT / "src"))

from teaching_platform.connectors.manager import ConnectionManager  # noqa: E402
from teaching_platform.connectors.unity_mcp import create_local_http_client  # noqa: E402
from teaching_platform.evidence.store import EvidenceStore  # noqa: E402
from teaching_platform.teaching import frame_evidence as fe  # noqa: E402
from teaching_platform.teaching import step_runner as sr  # noqa: E402
from teaching_platform.teaching.unity_target import validate_project_root  # noqa: E402
from teaching_platform.teaching.gui_executor import (  # noqa: E402
    GuiExecutor,
    PyAutoGuiBackend,
    TesseractRecognizer,
)
from teaching_platform.teaching.planner import find_recipe, validate_recipe  # noqa: E402

CANDIDATE_ID = "unity.p2.isolated"
CAPABILITIES = frozenset({"read", "scene_read"})


class SyncPlugin:
    """同步化的 MCP 工具调用：每次调用新建一条会话。

    为什么每次重建：Unity 域的重新加载会让旧会话失效，而一次配方预演要跑好几分钟；
    复用一个长会话会把"编辑器重载"变成"读到一半断掉"。
    """

    def __init__(self, endpoint: str, timeout: float = 30.0, unity_instance: str = "") -> None:
        self.endpoint = endpoint
        self.timeout = timeout
        self.unity_instance = unity_instance

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._run_with_deadline(self._call(tool, arguments), f"工具 {tool}")

    def _run_with_deadline(self, awaitable: Any, operation: str) -> Any:
        try:
            return asyncio.run(asyncio.wait_for(awaitable, timeout=self.timeout))
        except TimeoutError as exc:
            raise TimeoutError(f"Unity MCP {operation} 调用超时（{self.timeout:g} 秒）。") from exc

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with create_local_http_client(self.timeout) as http:
            async with streamable_http_client(self.endpoint, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    routed_arguments = dict(arguments)
                    if self.unity_instance:
                        routed_arguments["unity_instance"] = self.unity_instance
                    return _payload(await session.call_tool(tool, routed_arguments))

    def verify_project_root(self, expected: str) -> None:
        if not self.unity_instance:
            raise ValueError("核对 Unity 工程根目录必须显式指定 --unity-instance")
        self._run_with_deadline(self._verify_project_root(expected), "project/info 校验")

    async def _verify_project_root(self, expected: str) -> None:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from pydantic.networks import AnyUrl

        last_error: Exception | None = None
        for attempt in range(5):
            try:
                async with create_local_http_client(self.timeout) as http:
                    async with streamable_http_client(self.endpoint, http_client=http) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            selected = await session.call_tool(
                                "set_active_instance", {"instance": self.unity_instance}
                            )
                            if selected.isError:
                                raise RuntimeError(_payload(selected))
                            resource = await session.read_resource(AnyUrl("mcpforunity://project/info"))
                            text = next(
                                (item.text for item in resource.contents if getattr(item, "text", "")), ""
                            )
                            payload = json.loads(text) if text else {}
                            actual = (payload.get("data") or {}).get("projectRoot")
                            if not actual:
                                raise RuntimeError("Unity project/info 未返回 projectRoot")
                            validate_project_root(str(actual), expected)
                            return
            except Exception as exc:
                last_error = exc
                if attempt == 4:
                    raise
                await asyncio.sleep(0.4)
        if last_error is not None:
            raise last_error

    def close(self) -> None:
        """兼容旧调用点：每次调用自建会话，没有需要关闭的常驻资源。"""


def _payload(result: Any) -> dict[str, Any]:
    """MCP 的 CallToolResult → dict（优先结构化内容）。"""

    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", "")
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
    return {}


def _objects(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    # `teaching_read_scene` 的返回体是 {success, message, error, data, hint}，对象在
    # data.objects 下面。以前只认顶层 objects / scene.objects，于是每步的 before/after
    # 都解析成空字典、差分恒为 0，六项可见性里的 result 永远判"本步之后场景没有任何
    # 变化"（P6 真机重跑时 create 明明建出了立方体也判 fail）。
    data = state.get("data") if isinstance(state.get("data"), dict) else {}
    items = (
        state.get("objects")
        or state.get("scene", {}).get("objects")
        or data.get("objects")
        or data.get("scene", {}).get("objects")
        or []
    )
    return {str(item.get("name")): item for item in items if isinstance(item, dict)}


#: `teaching_read_scene` 里对象之外、但保存类动作确实会改的状态字段。
SCENE_META_FIELDS = ("is_dirty", "active_scene", "root_count")


def _scene_meta(state: dict[str, Any]) -> dict[str, Any]:
    """场景级状态（保存只改这些：`is_dirty` 由真变假）。

    只比对象会漏掉 `unity.scene.save`：保存不改任何对象，但会把 `is_dirty` 从真
    变假。结果项如果只认对象差分，保存步永远判"本步之后场景没有任何变化"。
    """

    data = state.get("data") if isinstance(state.get("data"), dict) else {}
    return {field: data.get(field) for field in SCENE_META_FIELDS if field in data}


def _diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    old, new = _objects(before), _objects(after)
    if any(old[name].get("instance_id") != new[name].get("instance_id") for name in old.keys() & new.keys()):
        return "有同名对象被替换"
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed: list[dict[str, Any]] = []
    for name in sorted(set(old) & set(new)):
        for field in ("position", "rotation_euler", "scale", "components", "active", "parent"):
            if old[name].get(field) != new[name].get(field):
                changed.append({"name": name, "field": field, "before": old[name].get(field), "after": new[name].get(field)})
    old_meta, new_meta = _scene_meta(before), _scene_meta(after)
    for field, value in old_meta.items():
        if new_meta.get(field) != value:
            changed.append({"name": "<scene>", "field": field, "before": value, "after": new_meta.get(field)})
    return {"added": added, "removed": removed, "changed": changed, "total": len(added) + len(removed) + len(changed)}


MONITORED_ACTIONS = {
    "unity.object.create_primitive", "unity.object.rename", "unity.transform.set", "unity.scene.save",
}


def _state_data(state: Mapping[str, Any]) -> Mapping[str, Any]:
    data = state.get("data", state)
    if state.get("success") is False or not isinstance(data, Mapping) or not isinstance(data.get("objects"), list):
        raise RuntimeError("Unity 未返回有效的场景快照")
    return data


def _verify_result(step: Mapping[str, Any], before: dict[str, Any], after: dict[str, Any], diff: Mapping[str, Any]) -> str:
    old_scene, new_scene = _state_data(before), _state_data(after)
    if old_scene.get("active_scene") != new_scene.get("active_scene"):
        return "活动场景已切换"
    for scene in (old_scene, new_scene):
        names = [obj.get("name") for obj in scene["objects"]]
        if not all(isinstance(name, str) and name for name in names) or len(names) != len(set(names)):
            return "场景存在无法唯一定位的对象名称"
    action = step.get("action")
    params = step.get("parameters") or {}
    target = step.get("target")
    old, new = _objects(before), _objects(after)
    fields = [item for item in diff["changed"] if item["name"] != "<scene>"]
    name = params.get("name")
    if action == "unity.object.create_primitive":
        obj = new.get(name, {})
        matches = (diff["added"] == [name] and not diff["removed"] and not fields
                   and obj.get("primitive") == params.get("primitive")
                   and ("position" not in params or _vector_matches(obj.get("position"), params["position"])))
    elif action == "unity.object.rename":
        previous, renamed = old.get(target, {}), new.get(name, {})
        matches = (diff["added"] == [name] and diff["removed"] == [target] and not fields
                   and previous and renamed
                   and all(previous.get(key) == renamed.get(key)
                           for key in ("position", "rotation_euler", "scale", "parent", "components", "active", "primitive"))
                   and type(previous.get("instance_id")) is int
                   and previous["instance_id"] == renamed.get("instance_id"))
    elif action == "unity.transform.set":
        expected = {key: params[key] for key in ("position", "rotation_euler", "scale") if key in params}
        matches = (bool(expected) and target in old and target in new
                   and not diff["added"] and not diff["removed"]
                   and all(item["name"] == target and item["field"] in expected for item in fields)
                   and all(_vector_matches(new[target].get(key), value) for key, value in expected.items()))
    elif action == "unity.scene.save":
        scene_path = params.get("scene_path") or params.get("scene_resource_id") or old_scene.get("active_scene")
        matches = (bool(scene_path) and new_scene.get("active_scene") == scene_path
                   and new_scene.get("is_dirty") is False
                   and not diff["added"] and not diff["removed"] and not fields)
    else:
        return "此动作没有配置只读结果核验"
    return "" if matches else "Unity 实际修改与步骤预期不一致"


def _vector_matches(actual: Any, expected: Any) -> bool:
    return (isinstance(actual, (list, tuple)) and isinstance(expected, (list, tuple))
            and len(actual) == len(expected) == 3
            and all(isinstance(a, (int, float)) and isinstance(b, (int, float))
                    and abs(a - b) <= 0.001 for a, b in zip(actual, expected)))


def _console_items(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    if response.get("success") is False:
        raise RuntimeError(str(response.get("error") or "Unity Console 读取失败"))
    data = response.get("data", response)
    items = data if isinstance(data, list) else data.get("items", []) if isinstance(data, Mapping) else []
    if not isinstance(items, list):
        raise RuntimeError("Unity Console 返回了无效结构")
    return [dict(item) if isinstance(item, Mapping) else {"message": str(item)} for item in items]


def _console_signature(item: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(item.get("type") or "").lower(),
        str(item.get("message") or ""),
        str(item.get("file") or ""),
        str(item.get("line") or ""),
    )


def _console_delta(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    remaining = Counter(_console_signature(item) for item in before)
    added: list[dict[str, Any]] = []
    for item in after:
        signature = _console_signature(item)
        if remaining[signature]:
            remaining[signature] -= 1
        else:
            added.append(item)
    errors = [item for item in added if _console_signature(item)[0] in {"error", "exception", "assert"}]
    warnings = [item for item in added if _console_signature(item)[0] == "warning"]
    return {"added": added, "errors": errors, "warnings": warnings}


class UnityProjectFileMonitor:
    """只读轮询 Unity 项目文件元数据；不扫描 Library，也不读取文件内容。"""

    def __init__(self, project_root: Path, *, clock_id: str, interval_seconds: float = 0.5) -> None:
        self.project_root = project_root.resolve()
        self.clock_id = clock_id
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._previous: dict[str, tuple[int, int]] = {}
        self._events: list[dict[str, Any]] = []
        self._thread: threading.Thread | None = None
        self.started_at_unix_ms: int | None = None
        self.started_monotonic_ns: int | None = None

    def _snapshot(self) -> dict[str, tuple[int, int]]:
        paths: list[Path] = []
        for relative in ("Assets", "ProjectSettings"):
            root = self.project_root / relative
            if root.is_dir():
                paths.extend(path for path in root.rglob("*") if path.is_file())
        for relative in ("Packages/manifest.json", "Packages/packages-lock.json"):
            path = self.project_root / relative
            if path.is_file():
                paths.append(path)
        result: dict[str, tuple[int, int]] = {}
        for path in paths:
            try:
                stat = path.stat()
                result[path.relative_to(self.project_root).as_posix()] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                continue
        return result

    def _poll_once(self) -> None:
        current = self._snapshot()
        now_unix_ms = time.time_ns() // 1_000_000
        now_monotonic_ns = time.monotonic_ns()
        events: list[dict[str, Any]] = []
        for relative in sorted(self._previous.keys() | current.keys()):
            old, new = self._previous.get(relative), current.get(relative)
            if old == new:
                continue
            change = "created" if old is None else "removed" if new is None else "modified"
            events.append({
                "path": relative,
                "change": change,
                "observed_at_unix_ms": now_unix_ms,
                "observed_monotonic_ns": now_monotonic_ns,
                "file_mtime_ns": new[0] if new else None,
                "size_bytes": new[1] if new else None,
                "clock_id": self.clock_id,
            })
        with self._lock:
            self._events.extend(events)
        self._previous = current

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self._poll_once()

    def start(self) -> None:
        self._previous = self._snapshot()
        self.started_at_unix_ms = time.time_ns() // 1_000_000
        self.started_monotonic_ns = time.monotonic_ns()
        self._thread = threading.Thread(target=self._run, name="unity-project-file-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(2.0, self.interval_seconds * 4))
        self._poll_once()
        with self._lock:
            events = list(self._events)
        return {
            "status": "complete",
            "scope": ["Assets", "ProjectSettings", "Packages/manifest.json", "Packages/packages-lock.json"],
            "interval_ms": int(self.interval_seconds * 1000),
            "started_at_unix_ms": self.started_at_unix_ms,
            "started_monotonic_ns": self.started_monotonic_ns,
            "stopped_at_unix_ms": time.time_ns() // 1_000_000,
            "stopped_monotonic_ns": time.monotonic_ns(),
            "clock_id": self.clock_id,
            "events": events,
        }


class SceneObserver:
    """只读观察者：状态差分给 `result`，帧窗口给其余五项。

    差分回答"场景变了吗"，帧窗口回答"界面上做了什么、看到了什么"。两者共用同一个
    `action_id`：帧、差分、键鼠事件的序号都落在本步 `evidence_range` 内。
    """

    def __init__(
        self,
        plugin: SyncPlugin,
        store: EvidenceStore,
        *,
        run_id: str = "",
        calibration: sr.CalibrationProfile | None = None,
        capture: Any = None,
        monitor: bool = False,
        editor_pid: int | None = None,
        project_root: str = "",
    ) -> None:
        self.plugin = plugin
        self.store = store
        self.run_id = run_id
        self.calibration = calibration
        self.capture = capture
        self.monitor = monitor
        self.editor_pid = editor_pid
        self.project_root = project_root
        self._change_epoch: int | None = None
        self._before: dict[str, Any] = {}
        self._step_id = ""
        self._step_started_at_ms = 0
        self._step_started_monotonic_ns = 0
        self._row: int | None = None
        self._window: fe.FrameWindow | None = None
        self._console_before: list[dict[str, Any]] = []
        self._console_baseline: list[dict[str, Any]] | None = None
        self._console_deltas: list[dict[str, Any]] = []

    def read_state(self) -> dict[str, Any]:
        state = self.plugin.call("teaching_read_scene", {"include_components": True})
        if self.monitor:
            data = _state_data(state)
            if not data.get("project_root"):
                raise RuntimeError("Unity 快照缺少工程根目录")
            validate_project_root(str(data["project_root"]), self.project_root)
            if data.get("editor_pid") != self.editor_pid or data.get("is_playing") is not False:
                raise RuntimeError("Unity 进程与目标不符，或编辑器处于运行模式")
        return state

    def read_console(self) -> list[dict[str, Any]]:
        response = self.plugin.call("read_console", {
            "action": "get", "types": ["error", "warning"], "count": "500", "format": "json",
        })
        return _console_items(response)

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        try:
            response = self.plugin.call("teaching_collect_changes", {"after_sequence": int(after_sequence)})
            candidate = response.get("data", response)
            if self.monitor and (response.get("success") is False or not isinstance(candidate, Mapping)
                                 or not isinstance(candidate.get("last_sequence"), int)
                                 or candidate["last_sequence"] < after_sequence):
                raise RuntimeError("Unity 变更游标无效或已重置")
            if self.monitor:
                epoch = candidate.get("epoch")
                if not isinstance(epoch, int) or (self._change_epoch is not None and epoch != self._change_epoch):
                    raise RuntimeError("Unity 变更采集已重启，无法连续核对")
                if self._change_epoch is not None and candidate.get("first_sequence", 0) > after_sequence + 1:
                    raise RuntimeError("Unity 变更记录出现遗漏")
                self._change_epoch = epoch
        except Exception as exc:
            if not self.monitor or not self._step_id:
                raise
            return {"entries": [], "windows": [], "last_sequence": after_sequence,
                    "monitor_error": str(exc)}
        data = response.get("data") if isinstance(response.get("data"), Mapping) else response
        entries = [
            dict(item)
            for item in data.get("entries") or []
            if isinstance(item, Mapping)
            and isinstance(item.get("sequence"), int)
            and int(item["sequence"]) > int(after_sequence)
        ]
        windows = [dict(item) for item in data.get("windows") or [] if isinstance(item, Mapping)]
        now_ms = time.time_ns() // 1_000_000
        gui_events = [
            event
            for event in (self._window.events if self._window is not None else [])
            if isinstance(event, Mapping) and event.get("kind") in fe.INTERACTION_EVENT_KINDS
        ]
        event_sequences = self._window.event_sequences if self._window is not None else []
        action_id = self._action_id(self._step_id)
        if gui_events and event_sequences:
            for item in entries:
                source = str(item.get("source") or "")
                at_ms = item.get("at_unix_ms")
                if (
                    item.get("input_channel") == "unknown"
                    and item.get("action_id") is None
                    and source in {"object_change_events", "undo_modifications"}
                    and isinstance(at_ms, int)
                    and self._step_started_at_ms <= at_ms <= now_ms
                ):
                    item["action_id"] = action_id
                    item["input_channel"] = "gui"
            if not self.monitor:
                has_observed_change = any(
                    item.get("stage") == "step_diff"
                    and int((item.get("payload") or {}).get("total") or 0) > 0
                    for item in self.store.list_action(action_id)
                )
                if has_observed_change and not any(item.get("action_id") == action_id for item in entries):
                    entries.append(
                        {
                            "action_id": action_id,
                            "input_channel": "gui",
                            "source": "gui_observer",
                            "kind": "observed_state_change",
                        }
                    )
        outside_step_entries = []
        if self.monitor and self._step_id:
            outside_step_entries = [item for item in entries
                                    if isinstance(item.get("at_unix_ms"), int)
                                    and not self._step_started_at_ms <= item["at_unix_ms"] <= now_ms]
            outside_sequences = {item["sequence"] for item in outside_step_entries}
            entries = [item for item in entries
                       if item["sequence"] not in outside_sequences]
            windows = [item for item in windows
                       if not isinstance(item.get("ended_ms"), int) or not item["ended_ms"]
                       or item["ended_ms"] >= self._step_started_at_ms]
        if gui_events and event_sequences and not any(item.get("action_id") == action_id for item in windows):
            windows.append(
                {
                    "action_id": action_id,
                    "input_channel": "gui",
                    "source": "gui_executor",
                    "evidence_sequences": list(event_sequences),
                }
            )
        return {
            "entries": entries,
            "windows": windows,
            "last_sequence": int(data.get("last_sequence") or after_sequence),
            **({"observed_at_unix_ms": now_ms, "step_started_at_unix_ms": self._step_started_at_ms,
                "outside_step_entries": outside_step_entries}
               if self.monitor else {}),
        }

    def _action_id(self, step_id: str) -> str:
        # 和 step_runner / GuiInteractor 保持同一口径，否则帧证据会挂在别人名下。
        return f"{self.run_id}-{step_id}" if step_id else self.run_id

    def begin_step(self, step: dict[str, Any]) -> None:
        """由交互器在第一步子动作前调用：记下本步执行前的场景，并开一个帧窗口。"""

        step_id = str(step.get("step_id") or "")
        if step_id != self._step_id:
            self._step_id = step_id
            self._step_started_at_ms = time.time_ns() // 1_000_000
            self._step_started_monotonic_ns = time.monotonic_ns()
            self._before = {}
            self._row = None
            self._window = (
                fe.FrameWindow(
                    self.store,
                    action_id=self._action_id(step_id),
                    step_id=step_id,
                    capture=self.capture,
                )
                if self.capture is not None
                else None
            )
            self._before = self.read_state()
            if self.monitor:
                self._console_before = self.read_console()
                if self._console_baseline is None:
                    self._console_baseline = list(self._console_before)
                scene = _state_data(self._before)
                names = [obj.get("name") for obj in scene["objects"]]
                if len(names) != len(set(names)):
                    self._before = {}
                    raise RuntimeError("场景存在重名对象，当前 GUI 配方无法唯一定位")
                action = step.get("action")
                params = step.get("parameters") or {}
                if action in {"unity.object.rename", "unity.transform.set"} and step.get("target") not in names:
                    raise RuntimeError("配方的目标对象不在活动场景中")
                if action in {"unity.object.create_primitive", "unity.object.rename"} and params.get("name") in names:
                    raise RuntimeError("配方的预期对象名称已经存在")
                expected_scene = params.get("scene_path") or params.get("scene_resource_id")
                if action == "unity.scene.save" and expected_scene and scene.get("active_scene") != expected_scene:
                    raise RuntimeError("活动场景与配方要求保存的场景不符")

    def begin_subaction(self, subaction: str, step: dict[str, Any] | None = None) -> None:
        if self._window is not None and not self.monitor:
            self._window.begin_subaction(subaction)

    def end_subaction(
        self,
        subaction: str,
        step: dict[str, Any] | None = None,
        outcome: Mapping[str, Any] | None = None,
        error: str = "",
    ) -> None:
        if self._window is None:
            return
        recorded = outcome if isinstance(outcome, Mapping) else None
        if recorded is None and error:
            recorded = {"ok": False, "error": error}
        if self.monitor:
            self._window.record_outcome(subaction, recorded)
        else:
            self._window.end_subaction(subaction, recorded)

    def probe_frame(self, field_name: str) -> None:
        """`GuiExecutor.probe` 的回调：菜单矩形点完、菜单已展开时补一帧。"""

        if self._window is not None and not self.monitor:
            self._window.shot("click_menu", "probe", detail=str(field_name))

    def capture_review(self) -> str | None:
        shot = self._window.shot("review", "after") if self._window is not None else None
        return shot.path if shot is not None else None

    def note_key_events(self, subaction: str, sequence: int, events: list[Mapping[str, Any]]) -> None:
        if self._window is not None:
            self._window.record_events(sequence, events)

    def window(self) -> fe.FrameWindow | None:
        return self._window

    def observe(self, step: dict[str, Any], *, item: str, action_id: str = "") -> dict[str, Any]:
        if item != "result":
            return fe.judge(item, step=step, calibration=self.calibration, window=self._window)
        if self._row is None:
            if self.monitor:
                _state_data(self._before)
            after = self.read_state()
            if self.monitor:
                _state_data(after)
            diff = _diff(self._before, after)
            if self.monitor:
                console_after = self.read_console()
                console_delta = _console_delta(self._console_before, console_after)
                reason = _verify_result(step, self._before, after, diff)
                if not reason and console_delta["errors"]:
                    reason = "本步期间 Unity Console 出现新增错误"
                console_delta.update({
                    "observed_at_unix_ms": time.time_ns() // 1_000_000,
                    "observed_monotonic_ns": time.monotonic_ns(),
                    "clock_id": self.store.clock_id,
                })
                self._console_deltas.append({"step_id": str(step.get("step_id") or ""), **console_delta})
                diff.update({
                    "verified": not reason,
                    "reason": reason,
                    "console_delta": console_delta,
                    "started_at_unix_ms": self._step_started_at_ms,
                    "observed_at_unix_ms": time.time_ns() // 1_000_000,
                    "started_monotonic_ns": self._step_started_monotonic_ns,
                    "observed_monotonic_ns": time.monotonic_ns(),
                    "clock_id": self.store.clock_id,
                    "added_objects": [_objects(after)[name] for name in diff["added"]],
                    "removed_objects": [_objects(self._before)[name] for name in diff["removed"]],
                })
            self._row = self.store.append(action_id, "step_diff", diff)
            self._diff = diff
        diff = getattr(self, "_diff", {})
        if self.monitor:
            return {"observed": diff["verified"], "verified": diff["verified"], "evidence": [self._row],
                    "reason": diff["reason"], "manual_review": not diff["verified"]}
        if not diff.get("total"):
            return {"observed": False, "reason": "本步之后场景没有任何变化", "manual_review": True}
        return {"observed": True, "evidence": [self._row], "detail": f"差分：+{len(diff['added'])} -{len(diff['removed'])} ~{len(diff['changed'])}"}

    def console_summary(self) -> dict[str, Any]:
        baseline = self._console_baseline or []
        baseline_errors = [item for item in baseline if _console_signature(item)[0] in {"error", "exception", "assert"}]
        baseline_warnings = [item for item in baseline if _console_signature(item)[0] == "warning"]
        return {
            "status": "monitored",
            "baseline": baseline,
            "baseline_error_count": len(baseline_errors),
            "baseline_warning_count": len(baseline_warnings),
            "steps": self._console_deltas,
            "new_error_count": sum(len(item["errors"]) for item in self._console_deltas),
            "new_warning_count": sum(len(item["warnings"]) for item in self._console_deltas),
        }


class GuiInteractor:
    """把子动作交给 GuiExecutor；向量字段按分量点选+键入。

    `store`/`run_id` 用于把执行器记下的键鼠事件流写成 `key_event` 证据，并把
    "子动作前后各一帧"的请求转给观察者（两者挂在同一个 `action_id` 下）。没给
    store 时（旧调用点）不写证据。观察者上的帧窗口钩子是可选能力：用 getattr
    探测，旧观察者（只有 begin_step）照样能跑。
    """

    def __init__(
        self,
        executor: GuiExecutor,
        calibration: sr.CalibrationProfile,
        observer: SceneObserver,
        *,
        store: EvidenceStore | None = None,
        run_id: str = "",
    ) -> None:
        self.executor = executor
        self.calibration = calibration
        self.observer = observer
        self.store = store
        self.run_id = run_id

    def perform(self, subaction: str, step: dict[str, Any], *, calibration: sr.CalibrationProfile | None = None) -> dict[str, Any]:
        step = dict(step)
        self.observer.begin_step(step)
        begin = getattr(self.observer, "begin_subaction", None)
        if callable(begin):
            begin(subaction, step)
        result: Mapping[str, Any] | None = None
        error = ""
        try:
            result = self.executor.perform(subaction, step, calibration=calibration or self.calibration)
        except Exception as exc:  # noqa: BLE001 - 原样抛回，但失败也要留下 after 帧
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            end = getattr(self.observer, "end_subaction", None)
            if callable(end):
                end(subaction, step, result, error)
        if self.store is not None and isinstance(result, Mapping):
            events = result.get("events")
            if events:
                step_id = str(step.get("step_id") or "")
                action_id = f"{self.run_id}-{step_id}" if step_id else self.run_id
                sequence = self.store.append(action_id, "key_event", {"step_id": step_id, "events": list(events)})
                note = getattr(self.observer, "note_key_events", None)
                if callable(note):
                    note(subaction, sequence, list(events))
        return result


_SAFE_FILE = re.compile(r"[^0-9A-Za-z_.\-\u4e00-\u9fff]+")


def _safe_name(value: str) -> str:
    cleaned = _SAFE_FILE.sub("-", str(value or "")).strip("-")
    return cleaned[:60] or "x"


class WindowFrameCapture:
    """真实窗口截图：每个子动作前后各一帧，落在 ``<out>/frames/<run_id>/``。

    前置条件：Unity 窗口没有被别的窗口遮住——截图抓的是屏幕像素，不是窗口纹理；
    被遮挡时宁可返回 None（不写证据行），也不能把别人的窗口当成 Unity 画面。
    """

    def __init__(
        self,
        backend: Any,
        window_title: str,
        *,
        run_id: str,
        directory: Path,
        root: Path,
    ) -> None:
        self.backend = backend
        self.window_title = window_title
        self.run_id = run_id
        self.directory = Path(directory)
        self.root = Path(root)
        self._index = 0

    def __call__(self, step_id: str, subaction: str, phase: str, detail: str = "") -> str | None:
        window = self.backend.find_window(self.window_title)
        if window is None:
            return None
        width = int(getattr(window, "width", 0) or 0)
        height = int(getattr(window, "height", 0) or 0)
        if width <= 0 or height <= 0:
            return None
        image = self.backend.screenshot(fe.FrameRegion(0, 0, width, height))
        save = getattr(image, "save", None)
        if not callable(save):
            return None
        self._index += 1
        name = f"{self._index:03d}-{_safe_name(step_id)}-{_safe_name(subaction)}-{_safe_name(phase)}"
        if detail:
            name += f"-{_safe_name(detail)}"
        path = self.directory / f"{name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        save(str(path))
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:  # 目录不在工程根下：保留绝对路径，仍可复核
            return str(path)


def _load_calibration(path: Path) -> sr.CalibrationProfile:
    profile = sr.load_calibration(path)
    return profile


def _external_process_guard(pid: int | None):
    if pid is None:
        return None
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        def guard() -> None:
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                raise RuntimeError(f"external recording process {pid} is not running")
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
                    raise RuntimeError(f"external recording process {pid} is not running")
            finally:
                kernel32.CloseHandle(handle)

        return guard

    def guard() -> None:
        try:
            os.kill(pid, 0)
        except OSError as exc:
            raise RuntimeError(f"external recording process {pid} is not running") from exc

    return guard


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="在真实 Unity 上用 GUI 路径跑一条配方。")
    parser.add_argument("--root", default=".")
    parser.add_argument("--recipe-id", default="unity.gui.create_and_rename.v1")
    parser.add_argument("--recipe-file", help="Agent 提供的配方 JSON 路径")
    parser.add_argument("--run-id")
    parser.add_argument("--window-title")
    parser.add_argument("--verify-reopen", action="store_true", help="通过 Unity 重新加载已保存的场景并读回名称")
    parser.add_argument("--full-frame-evidence", action="store_true", help="启用逐子动作截图的教学验收模式")
    parser.add_argument("--calibration", default="calibration/unity-manual-test.json")
    parser.add_argument("--database", default="artifacts/p6-recipe/evidence.sqlite3")
    parser.add_argument("--out", default="artifacts/p6-recipe")
    parser.add_argument("--record-out", default=None, help="配方录制输出路径；启用后记录 PTS 定位与教程审核状态")
    parser.add_argument("--record-region", default=None, help="可选桌面采集区域 x,y,width,height；用于把外部可见标记纳入录像")
    parser.add_argument("--external-recording-pid", type=int, default=None, help="外部录制进程 PID；启用录制存活检查和子动作计时，不另开录制")
    parser.add_argument("--unity-instance", default="", help="显式 Unity 实例名或 Name@hash")
    parser.add_argument("--expected-project-root", default="", help="运行前必须匹配的 Unity 工程根目录")
    parser.add_argument("--project-root-preverified", action="store_true", help="项目根目录已由外层 P7 runner 在录制前核验")
    parser.add_argument("--dry-run", action="store_true", help="只打印接线结果，不驱动界面")
    args = parser.parse_args(argv)

    if bool(args.unity_instance) != bool(args.expected_project_root):
        parser.error("--unity-instance 与 --expected-project-root 必须同时提供")
    monitor = not args.full_frame_evidence
    if monitor and not args.dry_run and not args.unity_instance:
        parser.error("制作模式需要显式指定 --unity-instance 与 --expected-project-root")
    if args.project_root_preverified and not args.expected_project_root:
        parser.error("--project-root-preverified 需要 --expected-project-root")
    if args.external_recording_pid is not None and args.external_recording_pid <= 0:
        parser.error("--external-recording-pid 必须是正整数")

    root = Path(args.root).resolve()
    calibration = _load_calibration((root / args.calibration).resolve())
    if args.window_title:
        calibration = replace(calibration, window_title=args.window_title)
    if args.recipe_file:
        recipe = validate_recipe(json.loads((root / args.recipe_file).read_text(encoding="utf-8-sig")))
    else:
        from teaching_platform.teaching.planner import recipe_dir
        bundled_recipes = recipe_dir(root)
        recipe = find_recipe(args.recipe_id, directory=bundled_recipes if bundled_recipes.is_dir() else recipe_dir())
    if recipe is None:
        print(json.dumps({"status": "failed", "reason": f"未找到配方 {args.recipe_id}"}, ensure_ascii=False))
        return 2
    if monitor:
        unsupported = {step["action"] for step in recipe["steps"]} - MONITORED_ACTIONS
        if unsupported:
            parser.error(f"制作模式缺少以下动作的结果核验规则：{', '.join(sorted(unsupported))}")

    stamp = time.strftime("%Y%m%dT%H%M%S")
    run_id = args.run_id or f"p6-gui-{stamp}-{uuid.uuid4().hex[:8]}"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        parser.error("运行编号只接受字母、数字、下划线和短横线")

    if args.dry_run:
        print(json.dumps({
            "status": "dry_run",
            "execution_mode": "monitored" if monitor else "full_frame_evidence",
            "recipe": recipe["recipe_id"],
            "steps": [step["step_id"] for step in recipe["steps"]],
            "calibration": {"source": calibration.source, "window": calibration.window_title, "fields": sorted(calibration.fields)},
            "missing_for_gui": [f for f in ("file_menu", "save_item") if f not in calibration.fields],
        }, ensure_ascii=False, indent=2))
        return 0

    database = (root / args.database).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    store = EvidenceStore(database)

    manager = ConnectionManager.from_catalog(root / "connection_catalog")
    candidate, reasons = manager.select("unity", "2022.3.62f3c1", CAPABILITIES, only_candidate_id=CANDIDATE_ID)
    if candidate is None:
        print(json.dumps({"status": "failed", "reason": f"没有可用的隔离候选：{reasons}"}, ensure_ascii=False))
        return 2
    endpoint = str(candidate.configuration.get("endpoint") or "")

    plugin = SyncPlugin(endpoint, unity_instance=args.unity_instance)
    out_dir = (root / args.out).resolve()
    project_file_monitor: UnityProjectFileMonitor | None = None
    project_file_summary: dict[str, Any] = {"status": "not_started", "events": []}
    try:
        if args.expected_project_root and not args.project_root_preverified:
            plugin.verify_project_root(args.expected_project_root)
        editor_pid = None
        if monitor:
            identity = _state_data(plugin.call("teaching_read_scene", {"include_components": False}))
            if not identity.get("project_root"):
                raise RuntimeError("Unity 快照缺少工程根目录，请更新只读插件")
            validate_project_root(str(identity["project_root"]), args.expected_project_root)
            editor_pid = identity.get("editor_pid")
            if type(editor_pid) is not int or editor_pid <= 0 or identity.get("is_playing") is not False:
                raise RuntimeError("制作模式需要 Unity 只读插件报告有效进程及编辑状态，请更新插件并退出 Play Mode")
            project_file_monitor = UnityProjectFileMonitor(Path(args.expected_project_root), clock_id=store.clock_id)
            project_file_monitor.start()
        backend = PyAutoGuiBackend(editor_pid=editor_pid)
        capture = WindowFrameCapture(
            backend,
            calibration.window_title,
            run_id=run_id,
            directory=out_dir / "frames" / run_id,
            root=root,
        )
        observer = SceneObserver(
            plugin, store, run_id=run_id, calibration=calibration, capture=capture,
            monitor=monitor, editor_pid=editor_pid, project_root=args.expected_project_root,
        )
        recognizer = TesseractRecognizer(lang=calibration.ocr.lang, psm=calibration.ocr.psm)
        executor = GuiExecutor(
            backend=backend,
            recognizer=recognizer,
            window_title=calibration.window_title,
            allow_draft=True,
            probe=observer.probe_frame,
        )
        interactor = GuiInteractor(executor, calibration, observer, store=store, run_id=run_id)
        recording = None
        if args.record_out:
            from teaching_platform.recording.coordinator import RecordingConfig
            from teaching_platform.recording.ffmpeg_recorder import CaptureTarget
            if args.record_region:
                try:
                    region = tuple(int(value.strip()) for value in args.record_region.split(","))
                except ValueError:
                    parser.error("--record-region 必须是 x,y,width,height 的四个整数")
                if len(region) != 4 or region[2] <= 0 or region[3] <= 0:
                    parser.error("--record-region 必须是 x,y,width,height，宽高须为正数")
                target = CaptureTarget(region=region)
            else:
                target = CaptureTarget(window_title=calibration.window_title)
            recording = RecordingConfig((root / args.record_out).resolve(), target)
        report = sr.run_recipe(
            store=store,
            interactor=interactor,
            observer=observer,
            recipe=recipe,
            calibration=calibration,
            channel="gui",
            run_id=run_id,
            recording=recording,
            recording_guard=_external_process_guard(args.external_recording_pid),
            stop_on_unverified_result=monitor,
        )
        if args.verify_reopen and report.get("execution_status") == "verified":
            plugin.verify_project_root(args.expected_project_root)
            before = plugin.call("teaching_read_scene", {"include_components": True})
            scene = _scene_meta(before)
            scene_path = next(step["parameters"]["scene_resource_id"] for step in recipe["steps"] if step["action"] == "unity.scene.save")
            object_name = next(step["parameters"]["name"] for step in reversed(recipe["steps"]) if step["action"] == "unity.object.rename")
            if scene.get("is_dirty") is not False or scene.get("active_scene") != scene_path:
                raise RuntimeError("当前场景与已保存目标不符，暂停重开核验")
            loaded = plugin.call("manage_scene", {"action": "load", "path": scene_path, "additive": False})
            after = plugin.call("teaching_read_scene", {"include_components": True})
            state = _state_data(after)
            validate_project_root(str(state.get("project_root") or ""), args.expected_project_root)
            matching = [obj for obj in state.get("objects", []) if obj.get("name") == object_name]
            passed = (loaded.get("success") is True and _scene_meta(after).get("active_scene") == scene_path
                      and _scene_meta(after).get("is_dirty") is False and len(matching) == 1)
            report["reopen_verification"] = {
                "passed": passed, "source": "unity_mcp", "scene": scene_path,
                "expected_name": object_name, "matching_objects": matching, "reload": loaded,
            }
            if not passed:
                report["execution_status"] = "needs_review"
        final_scene = None if monitor else plugin.call("teaching_read_scene", {"include_components": True})
    finally:
        try:
            if project_file_monitor is not None:
                project_file_summary = project_file_monitor.stop()
        finally:
            plugin.close()

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{run_id}.json" if monitor else out_dir / f"p6-recipe-{stamp}.json"
    target.write_text(json.dumps({
        "generated_at": stamp,
        "run_id": run_id,
        "report": report,
        "final_scene": final_scene,
        "monitoring": {
            "console": observer.console_summary() if monitor else {"status": "disabled"},
            "project_files": project_file_summary,
        },
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": report.get("status"),
        "execution_status": report.get("execution_status"),
        "teaching_status": report.get("teaching_status"),
        "teaching_publishable": report.get("teaching_publishable", False),
        "recording": report.get("recording"),
        "run_id": run_id,
        "evidence": str(target),
        "evidence_database": str(database),
        "console_new_errors": observer.console_summary().get("new_error_count", 0) if monitor else None,
        "project_file_changes": len(project_file_summary.get("events") or []),
        "steps": [{key: item[key] for key in
                   ("step_id", "state", "execution_state", "execution_reason", "review_frame") if key in item}
                  for item in report.get("steps") or []],
        "final_scene": final_scene,
    }, ensure_ascii=False))
    return 2 if monitor and report.get("execution_status") != "verified" else 0


if __name__ == "__main__":
    raise SystemExit(main())
