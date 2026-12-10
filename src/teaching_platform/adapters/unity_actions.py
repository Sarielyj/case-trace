"""Unity 动作执行器：把结构化模板的步骤翻译成本地 MCP 工具调用。

这一层是 P4 的唯一写入面入口：

- 每次动作都先过 :class:`ActionGate` 的本地授权（动作、对象、场景三重白名单）；
- 参数只做契约允许的映射，不接收任意 C# 或任意属性路径；
- 状态读回与变更日志都来自真实编辑器，不在这里造数据。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Mapping

from teaching_platform.connectors.readiness import run_coroutine_sync
from teaching_platform.core.action_gate import ActionGate, LocalActionGrant
from teaching_platform.core.errors import PlatformError

APPLY_TOOL = "teaching_apply_action"
SCENE_TOOL = "teaching_read_scene"
CHANGES_TOOL = "teaching_collect_changes"
CAPTURE_TOOL = "teaching_capture_scene"

_VECTOR_FIELDS = {
    "position": ("x", "y", "z"),
    "rotation_euler": ("rotation_x", "rotation_y", "rotation_z"),
    "scale": ("scale_x", "scale_y", "scale_z"),
    "expected_position": ("expected_x", "expected_y", "expected_z"),
}

_SCALAR_FIELDS = ("primitive", "name", "component_type", "parent_name", "material")


def _plugin_payload(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """拆开 MCP 工具返回的信封，得到 ``data``；失败时抛出可诊断的错误。"""

    if not isinstance(raw, Mapping):
        raise PlatformError("DISCONNECTED", "Unity 工具没有返回可解析的结果；未确认任何效果。")
    data = raw.get("data")
    if isinstance(data, Mapping):
        return dict(data)
    if raw.get("success") is False:
        code = str(raw.get("error") or "TOOL_FAILED")
        message = str(raw.get("message") or code)[:200]
        raise PlatformError(
            "PRECONDITION_FAILED" if code == "PRECONDITION_MISMATCH" else "NOT_READY",
            f"Unity 工具返回失败：{code}；未确认任何效果。",
            details=[{"code": code, "field": "result", "message": message or "TOOL_FAILED"}],
        )
    return dict(raw)


class UnityToolCaller:
    """按需建立会话的同步调用器；每次调用都重新确认活动实例。"""

    def __init__(
        self,
        *,
        endpoint: str,
        expected_project_root: str,
        expected_version: str,
        expected_instance_name: str,
        expected_server_name: str,
        expected_server_version: str,
        timeout: float = 30.0,
    ) -> None:
        self.endpoint = endpoint
        self.expected_project_root = expected_project_root
        self.expected_version = expected_version
        self.expected_instance_name = expected_instance_name
        self.expected_server_name = expected_server_name
        self.expected_server_version = expected_server_version
        self.timeout = timeout

    def __call__(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return run_coroutine_sync(lambda: self._call(tool_name, arguments, timeout=timeout))

    def _effective_timeout(self, timeout: float | None) -> float:
        if timeout is None:
            return self.timeout
        return max(min(self.timeout, float(timeout)), 1.0)

    async def _call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        from teaching_platform.connectors.unity_mcp import (
            create_local_http_client,
            format_exception_detail,
            validate_binding,
        )

        try:
            async with create_local_http_client(self._effective_timeout(timeout)) as http_client:
                async with streamable_http_client(self.endpoint, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        instance = await self._select_instance(session)
                        editor_state = await self._resource(session, "mcpforunity://editor/state")
                        project_info = await self._resource(session, "mcpforunity://project/info")
                        try:
                            validate_binding(
                                instance,
                                editor_state,
                                project_info,
                                expected_project_root=self.expected_project_root,
                                expected_version=self.expected_version,
                            )
                        except Exception as exc:  # noqa: BLE001 - 统一转成可诊断的平台错误
                            code = getattr(exc, "code", "wrong_session")
                            raise PlatformError(
                                "VERSION_MISMATCH" if code == "version_mismatch" else "NOT_READY",
                                f"Unity 身份核对失败：{getattr(exc, 'message', str(exc))}；未执行任何动作。",
                                details=[{"code": str(code), "field": "binding", "message": format_exception_detail(exc)[:400]}],
                            ) from exc
                        result = await session.call_tool(tool_name, dict(arguments))
                        return _extract(result)
        except PlatformError:
            raise
        except Exception as exc:  # noqa: BLE001 - 需要保留底层类型与消息用于诊断
            raise PlatformError(
                "DISCONNECTED",
                f"Unity MCP 调用失败（{tool_name}）；未确认任何效果。",
                details=[{"code": "MCP_CALL_FAILED", "field": tool_name, "message": format_exception_detail(exc)[:400]}],
            ) from exc

    async def _select_instance(self, session: Any) -> dict[str, Any]:
        instances = await self._resource(session, "mcpforunity://instances")
        entries = instances.get("instances") or []
        for item in entries:
            name = str(item.get("name") or item.get("id") or "")
            if name.split("@")[0] != self.expected_instance_name:
                continue
            # Unity 多实例时 set_active_instance 只认 Name@hash；单实例的列表项 name 不带 hash。
            handle = str(item.get("id") or "")
            if not handle and item.get("hash"):
                handle = f"{name.split('@')[0]}@{item['hash']}"
            await session.call_tool("set_active_instance", {"instance": handle or name})
            return dict(item)
        names = [str(item.get("name") or "") for item in entries]
        raise PlatformError(
            "DISCONNECTED",
            f"未找到 Unity 实例 {self.expected_instance_name}；可用实例：{names}；未执行任何动作。",
        )

    async def _resource(self, session: Any, uri: str) -> dict[str, Any]:
        result = await session.read_resource(uri)
        for item in getattr(result, "contents", None) or []:
            text = getattr(item, "text", None)
            if text:
                payload = json.loads(text)
                data = payload.get("data") if isinstance(payload, dict) else None
                return dict(data) if isinstance(data, dict) else dict(payload)
        return {}


def _extract(result: Any) -> dict[str, Any]:
    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"success": False, "error": "INVALID_JSON", "message": text[:400]}
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    return {"success": False, "error": "EMPTY_RESULT"}


class UnityActionExecutor:
    """实现 :class:`teaching_platform.core.orchestrator.TemplateExecutor` 的真实执行器。"""

    def __init__(
        self,
        caller: Callable[[str, Mapping[str, Any]], dict[str, Any]],
        *,
        project_root: str,
        instance_name: str,
        scene_path: str | None = None,
        grant: LocalActionGrant | None = None,
        gate: ActionGate | None = None,
    ) -> None:
        self.caller = caller
        self.project_root = project_root
        self.instance_name = instance_name
        self.scene_path = scene_path
        self.grant = grant
        self.gate = gate or ActionGate()
        self.last_scene_path = scene_path

    # ------------------------------------------------------------------ 编排器接口
    def apply(
        self,
        action: str,
        *,
        target_name: str | None,
        parameters: Mapping[str, Any],
        action_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        arguments = self._arguments(action, target_name=target_name, parameters=parameters, action_id=action_id)
        # 这条路径是插件工具直接改编辑器，动作窗口由 ActionExecutor 固定标成 editor_api；
        # 这里不再额外传 input_channel：不同插件版本的入参白名单不一致，多传一个未声明参数会被拒。
        self.gate.authorize_local_action(
            self.grant,
            project_root=self.project_root,
            action=action,
            target_name=target_name,
            scene_path=arguments.get("scene_path") or self.scene_path,
        )
        return _plugin_payload(self.caller(APPLY_TOOL, arguments, timeout=timeout))

    def read_state(self) -> dict[str, Any]:
        state = _plugin_payload(self._read(SCENE_TOOL, {"include_components": True}))
        scene = _scene_path(state.get("active_scene"))
        if scene:
            self.last_scene_path = scene
        return state

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        return _plugin_payload(self._read(CHANGES_TOOL, {"after_sequence": int(after_sequence)}))

    def capture(self, file_name: str) -> dict[str, Any]:
        """把当前 Scene View 存成证据截图；返回带路径的引用，供时间线回看。"""

        name = _safe_file_name(file_name)
        payload = _plugin_payload(self.caller(CAPTURE_TOOL, {"file_name": name}))
        reference = str(payload.get("path") or payload.get("full_path") or "")
        return {"ref": reference, "file_name": name, "captured": bool(reference)}

    def _read(self, tool_name: str, arguments: Mapping[str, Any], *, attempts: int = 6) -> dict[str, Any]:
        """只读调用可安全重试：短连接在场景刷新期间会短暂失败，失败不代表任何写入后果。"""

        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self.caller(tool_name, arguments)
            except PlatformError as exc:
                if exc.code not in {"DISCONNECTED", "NOT_READY"} or attempt == attempts:
                    raise
                last = exc
                time.sleep(min(1.5 * attempt, 6.0))
        raise last  # pragma: no cover - 循环内必返回或抛出

    # ------------------------------------------------------------------ 参数映射
    def _arguments(
        self,
        action: str,
        *,
        target_name: str | None,
        parameters: Mapping[str, Any],
        action_id: str,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"action": action, "action_id": action_id}
        if target_name is not None:
            arguments["target_name"] = target_name
        for name in _SCALAR_FIELDS:
            if parameters.get(name) is not None:
                arguments[name] = parameters[name]
        for vector, keys in _VECTOR_FIELDS.items():
            value = parameters.get(vector)
            if isinstance(value, (list, tuple)) and len(value) >= 3:
                for key, component in zip(keys, value):
                    arguments[key] = float(component)
        for key in (
            "x",
            "y",
            "z",
            "rotation_x",
            "rotation_y",
            "rotation_z",
            "scale_x",
            "scale_y",
            "scale_z",
            "expected_x",
            "expected_y",
            "expected_z",
        ):
            if parameters.get(key) is not None:
                arguments[key] = float(parameters[key])
        scene_path = (
            parameters.get("scene")
            or parameters.get("scene_path")
            or parameters.get("scene_resource_id")
            or self.last_scene_path
            or self.scene_path
        )
        if scene_path:
            arguments["scene_path"] = str(scene_path)
        return arguments


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_file_name(name: str) -> str:
    """Unity 只接受 Assets/Screenshots 下的纯文件名；这里把不合法字符换成下划线。"""

    cleaned = _SAFE_NAME.sub("_", str(name)).strip("._") or "capture"
    if not cleaned.lower().endswith(".png"):
        cleaned = f"{cleaned}.png"
    return cleaned[:120]


def _scene_path(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("path", "name"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
    return ""


def grant_for_template(template: Mapping[str, Any], *, project_root: str, scene_path: str | None, uses: int) -> LocalActionGrant:
    """为一次模板运行构造受限授权：动作来自模板，对象来自模板里出现的对象名。"""

    from teaching_platform.core.templates import template_actions

    targets: set[str] = set()
    for step in template.get("steps") or []:
        for key in ("target", "name"):
            value = step.get(key)
            if isinstance(value, str) and value:
                targets.add(value)
        parameters = step.get("parameters") or {}
        for key in ("name",):
            value = parameters.get(key)
            if isinstance(value, str) and value:
                targets.add(value)
    return LocalActionGrant.batch(
        project_root=project_root,
        actions=template_actions(template),
        targets=frozenset(targets),
        scene_path=scene_path,
        uses=max(uses, 1),
        origin="template",
        note=str(template.get("template_id") or ""),
    )
