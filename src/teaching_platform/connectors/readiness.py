from __future__ import annotations

import asyncio
import concurrent.futures
import os
import time
from typing import Any, Callable

from .unity_mcp import UnityConnectionError

#: 连接类错误的有限重试：单次 inspect 撞上编辑器结算窗口时，不把整轮判成断连。
#: 只对 ``UnityConnectionError``（握手中断/连接拒绝）重试；动作失败不在这一层重试。
DEFAULT_CONNECTION_ATTEMPTS = 2
DEFAULT_RETRY_BACKOFF_SECONDS = 0.3
CONNECTION_ATTEMPTS_ENV = "AI_TEACHING_UNITY_READINESS_ATTEMPTS"
RETRY_BACKOFF_ENV = "AI_TEACHING_UNITY_READINESS_BACKOFF_SECONDS"


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def _env_non_negative_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default

#: 契约 ``Capability.action_id`` 的固定取值；P1B 只做只读检查，故全部为不可写状态。
UNITY_WRITE_ACTIONS: tuple[str, ...] = (
    "unity.object.create_primitive",
    "unity.object.rename",
    "unity.transform.set",
    "unity.component.add",
    "unity.scene.save",
    "unity.scene.reopen",
    "unity.object.delete",
    "unity.hierarchy.reparent",
    "unity.material.set",
)

CAPABILITY_SCHEMA_REVISION = 1
CAPABILITY_MODES: tuple[str, ...] = ("production",)

READ_ONLY_ISSUE_CODE = "UNITY_WRITE_READ_ONLY_STAGE"
READ_ONLY_ISSUE_MESSAGE = (
    "P1B 只接入 Unity 只读能力：编辑器身份、工程与场景状态可核对，写入动作一律拒绝，"
    "待 P3 扩展动作与恢复阶段再开启受限写入。"
)


def run_coroutine_sync(factory: Callable[[], Any]) -> Any:
    """在没有事件循环的线程里直接运行协程；已有循环时改在独立线程运行，避免阻塞死锁。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(factory())).result()


def _issue(code: str, message: str, field: str | None = None) -> dict[str, Any]:
    return {"code": code, "field": field, "message": message[:2048]}


def _capability(action_id: str, *, read_only: bool) -> dict[str, Any]:
    return {
        "action_id": action_id,
        "schema_revision": CAPABILITY_SCHEMA_REVISION,
        "status": "unsupported" if read_only else "experimental",
        "modes": list(CAPABILITY_MODES),
        "native_write": not read_only,
        "state_read": True,
        "gui_teaching": False,
        "tested_profile_ids": [],
    }


def normalize_unity_readiness(
    report: dict[str, Any] | None,
    *,
    candidate_id: str,
    expected_version: str,
    expected_project_root: str,
    read_only: bool,
    observed_at_ms: int | None = None,
    error: str | None = None,
    probe_attempts: int = 1,
    connection_error: bool = False,
    connection_error_code: str | None = None,
) -> dict[str, Any]:
    """把连接器预检结果整理成平台侧只读能力结论；不做任何写入。"""
    report = report or {}
    status = str(report.get("status") or "unknown")
    connected = bool(report.get("connected"))
    bound = bool(report.get("bound"))
    instance = report.get("instance") if isinstance(report.get("instance"), dict) else {}
    binding = report.get("binding") if isinstance(report.get("binding"), dict) else {}
    editor_state = report.get("editor_state") if isinstance(report.get("editor_state"), dict) else {}
    scene = report.get("scene") if isinstance(report.get("scene"), dict) else {}
    compilation = editor_state.get("compilation") if isinstance(editor_state.get("compilation"), dict) else {}
    assets = editor_state.get("assets") if isinstance(editor_state.get("assets"), dict) else {}
    advice = editor_state.get("advice") if isinstance(editor_state.get("advice"), dict) else {}

    editor_version = instance.get("unity_version") or binding.get("unity_version")
    project_root = report.get("project_root") or binding.get("project_root")
    session_id = instance.get("session_id") or binding.get("session_id")
    editor = {
        "version": editor_version,
        "project_root": project_root,
        "instance_id": instance.get("id"),
        "session_id": session_id,
        "active_scene": _scene_path(scene) or _scene_path(editor_state.get("editor")),
        "is_compiling": bool(compilation.get("is_compiling")),
        "is_domain_reload_pending": bool(compilation.get("is_domain_reload_pending")),
        "external_changes_dirty": bool(assets.get("external_changes_dirty")),
        "ready_for_tools": advice.get("ready_for_tools"),
    }

    issues: list[dict[str, Any]] = []
    if error is not None:
        issues.append(_issue("UNITY_DISCONNECTED", f"未能建立或核对 Unity 连接：{error}"))
    if not connected:
        if error is None:
            issues.append(_issue("UNITY_DISCONNECTED", f"Unity 连接不可用（状态 {status}）；未做任何写入。"))
    elif not bound:
        issues.append(_issue("UNITY_NOT_BOUND", "已连上 MCP 服务但未唯一绑定到目标编辑器实例；未做任何写入。"))
    if connected and bound:
        if status != "ready":
            issues.append(
                _issue("UNITY_NOT_SETTLED", f"编辑器状态为 {status}，尚未稳定到可执行状态；未做任何写入。")
            )
        if editor_version is not None and editor_version != expected_version:
            issues.append(
                _issue(
                    "UNITY_VERSION_MISMATCH",
                    f"编辑器版本 {editor_version} 与登记版本 {expected_version} 不一致。",
                    field="editor.version",
                )
            )
        if project_root is not None and _normalize_root(project_root) != _normalize_root(expected_project_root):
            issues.append(
                _issue(
                    "UNITY_PROJECT_MISMATCH",
                    f"打开的工程 {project_root} 与登记工程 {expected_project_root} 不一致。",
                    field="editor.project_root",
                )
            )
    if read_only:
        issues.append(_issue(READ_ONLY_ISSUE_CODE, READ_ONLY_ISSUE_MESSAGE))

    identity_verified = bool(connected and bound and status == "ready") and not any(
        item["code"] in {"UNITY_VERSION_MISMATCH", "UNITY_PROJECT_MISMATCH"} for item in issues
    )
    write_gate = _write_gate(
        connected=connected,
        bound=bound,
        status=status,
        read_only=read_only,
        identity_verified=identity_verified,
    )
    return {
        "app_family": "unity",
        "candidate_id": candidate_id,
        "status": status,
        "connected": connected,
        "bound": bound,
        "identity_verified": identity_verified,
        "read_only": read_only,
        "write_gate": write_gate,
        "session_id": session_id,
        "editor": editor,
        "expected": {"version": expected_version, "project_root": expected_project_root},
        "capabilities": [_capability(action_id, read_only=read_only) for action_id in UNITY_WRITE_ACTIONS],
        "issues": issues,
        # 证据字段：区分"连接失败"与"动作失败"，并留下这轮预检实际试了几次。
        "probe_attempts": max(1, int(probe_attempts)),
        "connection_error": bool(connection_error),
        "connection_error_code": connection_error_code,
        "observed_at_ms": observed_at_ms if observed_at_ms is not None else time.time_ns() // 1_000_000,
    }


def _scene_path(container: Any) -> str | None:
    """场景字段在不同插件版本里是字符串或 {path,guid,name}；统一成路径字符串。"""
    if isinstance(container, str):
        return container or None
    if not isinstance(container, dict):
        return None
    for key in ("active_scene", "path"):
        value = container.get(key)
        if isinstance(value, dict):
            nested = value.get("path")
            if isinstance(nested, str) and nested:
                return nested
        elif isinstance(value, str) and value:
            return value
    return None


def _normalize_root(value: str) -> str:
    return str(value).replace("\\", "/").rstrip("/").casefold()


def _write_gate(
    *, connected: bool, bound: bool, status: str, read_only: bool, identity_verified: bool
) -> dict[str, Any]:
    if not connected:
        return {"allowed": False, "code": "DISCONNECTED", "message": "Unity 连接不可用，拒绝写入。"}
    if not bound:
        return {"allowed": False, "code": "NOT_READY", "message": "未唯一绑定到目标编辑器实例，拒绝写入。"}
    if not identity_verified:
        return {"allowed": False, "code": "NOT_READY", "message": "编辑器版本、工程或状态未核实，拒绝写入。"}
    if status != "ready":
        return {"allowed": False, "code": "NOT_READY", "message": f"编辑器状态为 {status}，拒绝写入。"}
    if read_only:
        return {"allowed": False, "code": "SCOPE_DENIED", "message": READ_ONLY_ISSUE_MESSAGE}
    return {"allowed": True, "code": "ok", "message": "写入状态已核实。"}


class UnityReadinessProbe:
    """同步探针：任何线程都能调用，返回平台侧只读结论。

    连接类错误（``UnityConnectionError``）默认只重试 1 次、退避 300 ms；两次都失败
    才把结论判成断连，避免编辑器结算窗口里的一次握手失败污染整轮 verdict。
    动作失败不走这一层，因此不会被重试掩盖。
    """

    def __init__(
        self,
        connector: Any,
        *,
        candidate_id: str,
        expected_version: str,
        expected_project_root: str,
        read_only: bool = True,
        connection_attempts: int | None = None,
        retry_backoff_seconds: float | None = None,
    ) -> None:
        self.connector = connector
        self.candidate_id = candidate_id
        self.expected_version = expected_version
        self.expected_project_root = expected_project_root
        self.read_only = read_only
        attempts = (
            connection_attempts
            if connection_attempts is not None
            else _env_positive_int(CONNECTION_ATTEMPTS_ENV, DEFAULT_CONNECTION_ATTEMPTS)
        )
        self.connection_attempts = max(1, int(attempts))
        backoff = (
            retry_backoff_seconds
            if retry_backoff_seconds is not None
            else _env_non_negative_float(RETRY_BACKOFF_ENV, DEFAULT_RETRY_BACKOFF_SECONDS)
        )
        self.retry_backoff_seconds = max(0.0, float(backoff))

    def _normalize(self, report: dict[str, Any] | None, *, error: str | None = None, **evidence: Any) -> dict[str, Any]:
        return normalize_unity_readiness(
            report,
            candidate_id=self.candidate_id,
            expected_version=self.expected_version,
            expected_project_root=self.expected_project_root,
            read_only=self.read_only,
            error=error,
            **evidence,
        )

    def __call__(self) -> dict[str, Any]:
        attempts = max(1, self.connection_attempts)
        for attempt in range(1, attempts + 1):
            try:
                report = run_coroutine_sync(self.connector.inspect)
            except UnityConnectionError as exc:
                detail = f"{exc.code}: {exc}"
                if getattr(exc, "detail", ""):
                    detail += f"（{exc.detail}）"
                if attempt < attempts:
                    if self.retry_backoff_seconds > 0:
                        time.sleep(self.retry_backoff_seconds)
                    continue
                return self._normalize(
                    None,
                    error=detail,
                    probe_attempts=attempt,
                    connection_error=True,
                    connection_error_code=str(exc.code or "connection_rejected"),
                )
            except Exception as exc:  # 非连接类的意外错误不重试，仍必须退化为"状态不明"
                return self._normalize(
                    None,
                    error=f"{type(exc).__name__}: {exc}",
                    probe_attempts=attempt,
                    connection_error=False,
                )
            return self._normalize(report, probe_attempts=attempt, connection_error=False)
        raise AssertionError("unreachable")  # pragma: no cover - 循环内必返回
