from __future__ import annotations

import ipaddress
import json
import math
from pathlib import PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class UnityConnectionError(RuntimeError):
    def __init__(self, message: str, code: str = "connection_rejected", *, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


def format_exception_detail(exc: BaseException) -> str:
    """把底层异常（含 ExceptionGroup 子异常与显式因果链）压成可持久化的一行诊断。"""
    parts: list[str] = []
    seen: set[int] = set()

    def walk(current: BaseException, depth: int, label: str = "") -> None:
        if id(current) in seen:
            return
        seen.add(id(current))
        prefix = f"{label} " if label else ""
        parts.append(f"{'  ' * depth}{prefix}{type(current).__name__}: {current}")
        nested = getattr(current, "exceptions", None)
        if isinstance(nested, (list, tuple)):
            for child in nested:
                if isinstance(child, BaseException):
                    walk(child, depth + 1, "sub")
        for label_text, linked in (
            ("cause", current.__cause__),
            ("context", None if current.__cause__ else current.__context__),
        ):
            if isinstance(linked, BaseException):
                walk(linked, depth + 1, label_text)

    walk(exc, 0)
    return " <- ".join(parts)


def editor_settled_problems(
    editor_state: dict[str, Any] | None, *, include_external_changes: bool = True
) -> list[str]:
    """列出阻止安全调用会触发 AssetDatabase 刷新的工具的就绪缺口。

    ``include_external_changes=False`` 用于同一轮已经保存过场景之后：保存本身会把
    ``external_changes_dirty`` 重新置真，此时真正危险的是仍在编译、仍在导入或等待域重载。
    """
    state = _data(editor_state)
    compilation = state.get("compilation", {})
    assets = state.get("assets", {})
    problems: list[str] = []
    if compilation.get("is_compiling") is True:
        problems.append("is_compiling")
    if compilation.get("is_domain_reload_pending") is True:
        problems.append("is_domain_reload_pending")
    if assets.get("is_updating") is True:
        problems.append("is_updating")
    if include_external_changes and assets.get("external_changes_dirty") is True:
        problems.append("external_changes_dirty")
    return problems


P2_ALLOWED_TOOLS = frozenset(
    {
        "teaching_read_state",
        "teaching_set_position",
        "teaching_set_inspector",
        "teaching_capture_scene",
        "teaching_reopen_scene",
    }
)


def validate_p2_tool_call(tool_name: str, arguments: dict[str, Any]) -> None:
    if tool_name not in P2_ALLOWED_TOOLS:
        raise UnityConnectionError("P2 仅允许调用固定的状态读取、Inspector 和 Transform 工具。", "capability_missing")
    if not isinstance(arguments, dict):
        raise UnityConnectionError("P2 工具参数必须为对象。", "invalid_arguments")
    if tool_name == "teaching_set_position":
        numeric = ("expected_x", "expected_y", "expected_z", "x", "y", "z")
        if set(arguments) != {"target_name", *numeric} or arguments.get("target_name") != "P2Target":
            raise UnityConnectionError("Transform 写入参数不在 P2 固定范围内。", "invalid_arguments")
        values = [arguments[key] for key in numeric]
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or abs(value) > 10
            for value in values
        ):
            raise UnityConnectionError("Transform 参数必须是 -10 至 10 之间的有限数值。", "invalid_arguments")


def validate_p2_rejection_test(case: str, arguments: dict[str, Any]) -> None:
    if case not in {"wrong_target", "illegal_parameter", "wrong_precondition"}:
        raise UnityConnectionError("P2 只允许执行三种固定的拒绝场景。", "invalid_rejection_test")
    if not isinstance(arguments, dict):
        raise UnityConnectionError("P2 拒绝场景参数必须为对象。", "invalid_arguments")
    if case == "wrong_target" and arguments.get("target_name") != "P2Sentinel":
        raise UnityConnectionError("错误对象场景必须指定 P2Sentinel。", "invalid_arguments")
    if case == "illegal_parameter" and (
        arguments.get("target_name") != "P2Target" or arguments.get("x") != 11.0
    ):
        raise UnityConnectionError("非法参数场景必须把 X 值设为 11。", "invalid_arguments")
    if case == "wrong_precondition" and (
        arguments.get("target_name") != "P2Target"
        or arguments.get("expected_x") != -9.0
        or arguments.get("expected_y") != -9.0
        or arguments.get("expected_z") != -9.0
    ):
        raise UnityConnectionError("错误前置状态场景必须使用固定的不匹配前态。", "invalid_arguments")


def create_local_http_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout), trust_env=False)


def validate_local_endpoint(endpoint: str) -> str:
    try:
        parsed = urlsplit(endpoint)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise UnityConnectionError("Unity MCP 地址无效。", "invalid_endpoint") from exc

    if parsed.scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password:
        raise UnityConnectionError("Unity MCP 地址无效。", "invalid_endpoint")
    if port is None or not parsed.path:
        raise UnityConnectionError("Unity MCP 地址无效。", "invalid_endpoint")

    try:
        is_loopback = ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise UnityConnectionError("Unity MCP 仅允许本机回环地址。", "non_local_endpoint")
    return endpoint


def parse_instances_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    instances = payload.get("instances")
    count = payload.get("instance_count")
    if not isinstance(instances, list) or type(count) is not int or count != len(instances):
        raise UnityConnectionError("Unity MCP 会话列表格式无效。", "handshake_failed")
    if any(not isinstance(item, dict) for item in instances):
        raise UnityConnectionError("Unity MCP 会话列表格式无效。", "handshake_failed")
    return instances


def validate_server_info(
    actual_name: str,
    actual_version: str,
    expected_name: str,
    expected_version: str,
) -> None:
    if actual_name != expected_name or actual_version != expected_version:
        raise UnityConnectionError("Unity MCP 服务端名称或版本与连接目录不匹配。", "version_mismatch")


def validate_session_continuity(original: dict[str, Any], current: dict[str, Any]) -> None:
    if original.get("id") != current.get("id") or original.get("session_id") != current.get("session_id"):
        raise UnityConnectionError("Unity MCP 会话在只读预检期间发生变化。", "wrong_session")


def _data(value: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    data = value.get("data", value)
    return data if isinstance(data, dict) else {}


def _project_root(project_info: dict[str, Any]) -> str:
    data = _data(project_info)
    return str(data.get("projectRoot") or data.get("project_root") or "")


def _normalise_windows_path(value: str) -> str:
    return PureWindowsPath(value.strip()).as_posix().rstrip("/").casefold()


def classify_editor_status(
    instances: list[dict[str, Any]],
    project_info: dict[str, Any] | None,
    editor_state: dict[str, Any] | None,
) -> str:
    if not instances:
        return "editor_closed"
    if not _project_root(project_info or {}):
        return "project_not_open"

    state = _data(editor_state)
    compilation = state.get("compilation", {})
    if compilation.get("is_compiling") or compilation.get("is_domain_reload_pending"):
        return "compiling"

    advice = state.get("advice", {})
    staleness = state.get("staleness", {})
    if staleness.get("is_stale") or advice.get("ready_for_tools") is not True:
        return "stale"
    return "ready"


def validate_binding(
    instance: dict[str, Any],
    editor_state: dict[str, Any],
    project_info: dict[str, Any],
    *,
    expected_project_root: str,
    expected_version: str,
    expected_session_id: str | None = None,
) -> dict[str, str]:
    state = _data(editor_state)
    unity = state.get("unity", {})
    project_root = _project_root(project_info)
    session_id = str(instance.get("session_id") or "")
    instance_id = str(instance.get("id") or "")

    if not instance_id or not session_id or expected_session_id and session_id != expected_session_id:
        raise UnityConnectionError("Unity MCP 会话不匹配。", "wrong_session")
    if unity.get("instance_id") != instance_id:
        raise UnityConnectionError("Unity MCP 会话不匹配。", "wrong_session")
    if _normalise_windows_path(project_root) != _normalise_windows_path(expected_project_root):
        raise UnityConnectionError("Unity 工程路径不匹配。", "wrong_project")

    versions = {
        str(instance.get("unity_version") or ""),
        str(unity.get("unity_version") or ""),
        str(_data(project_info).get("unityVersion") or ""),
    }
    if versions != {expected_version}:
        raise UnityConnectionError("Unity 版本信息缺失或不匹配。", "version_mismatch")

    return {
        "instance_id": instance_id,
        "session_id": session_id,
        "project_root": project_root.replace("\\", "/"),
        "unity_version": expected_version,
    }


def _read_resource_payload(result: Any) -> dict[str, Any]:
    if len(result.contents) != 1 or not hasattr(result.contents[0], "text"):
        raise UnityConnectionError("Unity MCP 返回了无法读取的资源内容。", "handshake_failed")
    try:
        payload = json.loads(result.contents[0].text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise UnityConnectionError("Unity MCP 资源内容不是有效 JSON。", "handshake_failed") from exc
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise UnityConnectionError("Unity MCP 资源读取失败。", "handshake_failed")
    return payload


def _structured_tool_response(result: Any, *, mark_tool_invoked: bool = False) -> dict[str, Any] | None:
    if not isinstance(result.structuredContent, dict):
        return None
    response = dict(result.structuredContent)
    if "code" not in response:
        # 插件把处理器的返回包在 {success,message,error,data,hint} 信封里，
        # 拒绝码位于 data.code；提到顶层才能与验收断言对齐。
        data = response.get("data")
        if isinstance(data, dict) and isinstance(data.get("code"), str):
            response["code"] = data["code"]
    if mark_tool_invoked:
        response["tool_invoked"] = True
    return response


class UnityMCPConnector:
    """通过本机 MCP for Unity 会话执行只读发现、绑定和场景预检。"""

    def __init__(
        self,
        endpoint: str,
        expected_project_root: str,
        expected_version: str,
        expected_instance_name: str,
        expected_server_name: str,
        expected_server_version: str,
        expected_session_id: str | None = None,
        timeout: float = 10,
    ) -> None:
        self.endpoint = validate_local_endpoint(endpoint)
        self.expected_project_root = expected_project_root
        self.expected_version = expected_version
        self.expected_instance_name = expected_instance_name
        self.expected_server_name = expected_server_name
        self.expected_server_version = expected_server_version
        self.expected_session_id = expected_session_id
        self.timeout = timeout

    async def inspect(self) -> dict[str, Any]:
        try:
            async with create_local_http_client(self.timeout) as http_client:
                async with streamable_http_client(self.endpoint, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        initialized = await session.initialize()
                        validate_server_info(
                            initialized.serverInfo.name,
                            initialized.serverInfo.version,
                            self.expected_server_name,
                            self.expected_server_version,
                        )
                        resources = await session.list_resources()
                        tools = await session.list_tools()
                        resource_uris = {str(item.uri) for item in resources.resources}
                        required_uris = {
                            "mcpforunity://instances",
                            "mcpforunity://editor/state",
                            "mcpforunity://project/info",
                        }
                        if not required_uris.issubset(resource_uris):
                            raise UnityConnectionError("Unity MCP 缺少只读预检所需资源。", "capability_missing")
                        if "manage_scene" not in {item.name for item in tools.tools}:
                            raise UnityConnectionError("Unity MCP 未提供场景查询工具。", "capability_missing")

                        instances_payload = _read_resource_payload(
                            await session.read_resource("mcpforunity://instances")
                        )
                        instances = parse_instances_payload(instances_payload)
                        if not instances:
                            return self._result("editor_closed", initialized.serverInfo, instances_payload)

                        named = [
                            item for item in instances
                            if item.get("name") == self.expected_instance_name
                        ]
                        if len(named) != 1:
                            raise UnityConnectionError("无法唯一绑定预期的 Unity 会话。", "wrong_session")
                        instance = named[0]
                        await self._select_instance(session, instance["id"])

                        state = _read_resource_payload(
                            await session.read_resource("mcpforunity://editor/state")
                        )
                        project = _read_resource_payload(
                            await session.read_resource("mcpforunity://project/info")
                        )
                        if not _project_root(project):
                            return self._result(
                                "project_not_open", initialized.serverInfo, instances_payload,
                                instance=instance, editor_state=state, project_info=project,
                            )

                        current_payload = _read_resource_payload(
                            await session.read_resource("mcpforunity://instances")
                        )
                        current_instances = parse_instances_payload(current_payload)
                        current_named = [item for item in current_instances if item.get("id") == instance.get("id")]
                        if len(current_named) != 1:
                            raise UnityConnectionError("Unity MCP 会话在只读预检期间发生变化。", "wrong_session")
                        validate_session_continuity(instance, current_named[0])

                        binding = validate_binding(
                            instance,
                            state,
                            project,
                            expected_project_root=self.expected_project_root,
                            expected_version=self.expected_version,
                            expected_session_id=self.expected_session_id,
                        )
                        status = classify_editor_status(instances, project, state)
                        scene = None
                        if status in {"ready", "stale"}:
                            result = await session.call_tool(
                                "manage_scene",
                                {"action": "get_active", "unity_instance": binding["instance_id"]},
                            )
                            if result.isError or not isinstance(result.structuredContent, dict):
                                raise UnityConnectionError("Unity 活动场景只读查询失败。", "scene_query_failed")
                            scene = result.structuredContent
                            if scene.get("success") is not True:
                                raise UnityConnectionError("Unity 活动场景只读查询失败。", "scene_query_failed")

                        return self._result(
                            status,
                            initialized.serverInfo,
                            instances_payload,
                            instance=instance,
                            editor_state=state,
                            project_info=project,
                            binding=binding,
                            scene=scene,
                        )
        except UnityConnectionError:
            raise
        except Exception as exc:
            raise UnityConnectionError(
                f"Unity MCP 握手或只读查询失败（{type(exc).__name__}）。",
                "handshake_failed",
                detail=f"stage=inspect | {format_exception_detail(exc)}",
            ) from exc

    @staticmethod
    def _result(
        status: str,
        server_info: Any,
        instances_payload: dict[str, Any],
        *,
        instance: dict[str, Any] | None = None,
        editor_state: dict[str, Any] | None = None,
        project_info: dict[str, Any] | None = None,
        binding: dict[str, str] | None = None,
        scene: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "connected": True,
            "bound": binding is not None,
            "write_enabled": False,
            "server": {
                "name": server_info.name,
                "version": server_info.version,
            },
            "instance_count": instances_payload.get("instance_count", 0),
            "instance": {
                "id": instance.get("id"),
                "session_id": instance.get("session_id"),
                "unity_version": instance.get("unity_version"),
            } if instance else None,
            "binding": binding,
            "project_root": _project_root(project_info or {}) or None,
            "capabilities": ["project.read", "editor_state.read", "scene.read"]
            if binding else [],
            "editor_state": _data(editor_state) if editor_state else None,
            "scene": scene,
        }

    async def call_p2_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        validate_p2_tool_call(tool_name, arguments)
        return await self._call_bound_p2_tool(tool_name, arguments)

    async def call_p2_rejection_test(
        self,
        case: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        validate_p2_rejection_test(case, arguments)
        return await self._call_bound_p2_tool(
            "teaching_set_position", arguments, mark_tool_invoked=True
        )

    async def _call_bound_p2_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        mark_tool_invoked: bool = False,
    ) -> dict[str, Any]:
        if tool_name not in P2_ALLOWED_TOOLS:
            raise UnityConnectionError("Unity P2 工具不在固定白名单内。", "capability_missing")
        try:
            async with create_local_http_client(self.timeout) as http_client:
                async with streamable_http_client(self.endpoint, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        initialized = await session.initialize()
                        validate_server_info(
                            initialized.serverInfo.name,
                            initialized.serverInfo.version,
                            self.expected_server_name,
                            self.expected_server_version,
                        )
                        tools = await session.list_tools()
                        if tool_name not in {item.name for item in tools.tools}:
                            raise UnityConnectionError("当前 Unity 会话未注册所需 P2 工具。", "capability_missing")

                        first_payload = _read_resource_payload(
                            await session.read_resource("mcpforunity://instances")
                        )
                        instances = parse_instances_payload(first_payload)
                        named = [item for item in instances if item.get("name") == self.expected_instance_name]
                        if len(named) != 1:
                            raise UnityConnectionError("无法唯一绑定 P2 Unity 会话。", "wrong_session")
                        instance = named[0]
                        await self._select_instance(session, instance["id"])
                        project = _read_resource_payload(
                            await session.read_resource("mcpforunity://project/info")
                        )
                        latest_payload = _read_resource_payload(
                            await session.read_resource("mcpforunity://instances")
                        )
                        latest = [
                            item for item in parse_instances_payload(latest_payload)
                            if item.get("id") == instance.get("id")
                        ]
                        if len(latest) != 1:
                            raise UnityConnectionError("P2 写入前 Unity 会话发生变化。", "wrong_session")
                        validate_session_continuity(instance, latest[0])
                        if tool_name == "teaching_set_position":
                            if "teaching_reopen_scene" not in {item.name for item in tools.tools}:
                                raise UnityConnectionError("Unity 会话缺少安全刷新状态所需工具。", "capability_missing")
                            refreshed = await session.call_tool(
                                "teaching_reopen_scene",
                                {"unity_instance": instance["id"]},
                            )
                            if refreshed.isError or not isinstance(refreshed.structuredContent, dict):
                                raise UnityConnectionError("无法安全刷新已保存场景状态；未执行 Transform。", "editor_not_ready")
                            if refreshed.structuredContent.get("success") is False:
                                raise UnityConnectionError("当前场景未保存或无法重载；未执行 Transform。", "editor_not_ready")

                        state = _read_resource_payload(
                            await session.read_resource("mcpforunity://editor/state")
                        )
                        status = classify_editor_status(instances, project, state)
                        if tool_name == "teaching_set_position" and status != "ready":
                            raise UnityConnectionError("Unity 未处于可写就绪状态；未调用 P2 工具。", "editor_not_ready")
                        binding = validate_binding(
                            instance,
                            state,
                            project,
                            expected_project_root=self.expected_project_root,
                            expected_version=self.expected_version,
                            expected_session_id=self.expected_session_id,
                        )
                        result = await session.call_tool(
                            tool_name,
                            {**arguments, "unity_instance": binding["instance_id"]},
                        )
                        structured_response = _structured_tool_response(
                            result, mark_tool_invoked=mark_tool_invoked
                        )
                        if result.isError:
                            if structured_response is not None:
                                return structured_response
                            message = "; ".join(
                                item.text for item in result.content if hasattr(item, "text")
                            )
                            return {"success": False, "error": message or "Unity 工具返回错误。"}
                        if structured_response is None:
                            raise UnityConnectionError("Unity P2 工具未返回结构化状态。", "tool_call_failed")
                        return structured_response
        except UnityConnectionError:
            raise
        except Exception as exc:
            raise UnityConnectionError(
                "Unity P2 工具调用失败。",
                "tool_call_failed",
                detail=f"stage=p2:{tool_name} | {format_exception_detail(exc)}",
            ) from exc

    @staticmethod
    async def _select_instance(session: ClientSession, instance_id: str) -> None:
        result = await session.call_tool("set_active_instance", {"instance": instance_id})
        if result.isError or not isinstance(result.structuredContent, dict):
            raise UnityConnectionError("MCP 会话未能绑定指定 Unity 实例。", "wrong_session")
        if result.structuredContent.get("success") is False:
            raise UnityConnectionError("MCP 会话未能绑定指定 Unity 实例。", "wrong_session")
