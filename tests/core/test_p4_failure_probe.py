"""P4 失败探针回归：连接错误可以有限重试，但不得冒充"失败被记录"。

背景：``failure_recorded:unity.failure_probe.v1`` 这条检查曾因预检时一次
``handshake_failed`` 就把整条探针判成断连（``UNITY_DISCONNECTED``）而失败；
同时 capture 上线后单步成本从 3 涨到 5，旧的 ``max_tool_calls=6`` 会让探针在
尝试动作之前就 paused。两条用例分别守住两端：

1. 第一次 inspect 断连、第二次成功 —— 探针继续执行并记录动作失败，不判 paused；
2. 两次 inspect 都断连 —— 仍判连接错误；即使编排器记下了一次失败尝试，也不能
   算作"动作失败被记录"，检查必须失败。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Mapping

from teaching_platform.adapters.fake import FakeAdapter
from teaching_platform.connectors.readiness import UnityReadinessProbe
from teaching_platform.connectors.unity_mcp import UnityConnectionError
from teaching_platform.core.contracts import ContractRegistry
from teaching_platform.core.errors import PlatformError
from teaching_platform.core.service import FrameworkService
from teaching_platform.core.store import FrameworkStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSION = "2022.3.62f3c1"
FAILURE_PROBE = "unity.failure_probe.v1"
SAMPLE_PROJECT = str(PROJECT_ROOT / "samples" / "unity-p2-action")


def _load_p4_script() -> Any:
    """按文件路径加载 P4 脚本，复用它的摘要与判定函数（不执行 main）。"""

    path = PROJECT_ROOT / "scripts" / "run_unity_p4_templates.py"
    spec = importlib.util.spec_from_file_location("run_unity_p4_templates", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("run_unity_p4_templates", module)
    spec.loader.exec_module(module)
    return module


P4 = _load_p4_script()


def _ready_report() -> dict[str, Any]:
    return {
        "status": "ready",
        "connected": True,
        "bound": True,
        "project_root": SAMPLE_PROJECT,
        "instance": {
            "id": "unity-p2-action@73f81306a9b9e675",
            "unity_version": VERSION,
            "session_id": "8f0c1d2e-1111-4222-8333-944455556666",
        },
        "binding": {"project_root": SAMPLE_PROJECT, "unity_version": VERSION},
        "editor_state": {
            "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
            "assets": {"external_changes_dirty": False},
            "advice": {"ready_for_tools": True},
        },
        "scene": {"path": "Assets/Scenes/SampleScene.unity"},
    }


class _FlakyConnector:
    """前 ``failures`` 次 inspect 抛连接错误，之后返回就绪报告。"""

    def __init__(self, *, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    async def inspect(self) -> dict[str, Any]:
        self.calls += 1
        if self.calls <= self.failures:
            raise UnityConnectionError(
                "Unity MCP 握手或只读查询失败（ExceptionGroup）。",
                "handshake_failed",
                detail="stage=inspect | ExceptionGroup: no running event loop",
            )
        return _ready_report()


class _FailureExecutor:
    """内存执行器：重命名目标不存在，动作必然失败；带 capture 复现真实单步成本 5。"""

    def __init__(self, *, disconnected: bool = False) -> None:
        self.disconnected = disconnected
        self.sequence = 100
        self.apply_calls: list[str] = []

    def read_state(self) -> dict[str, Any]:
        return {
            "active_scene": "Assets/Scenes/SampleScene.unity",
            "is_dirty": True,
            "objects": [],
        }

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        self.sequence += 1
        return {
            "entries": [],
            "first_sequence": self.sequence,
            "last_sequence": self.sequence,
            "dropped": 0,
            "epoch": 1,
        }

    def apply(
        self,
        action: str,
        *,
        target_name: str | None,
        parameters: Mapping[str, Any],
        action_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.apply_calls.append(action)
        if self.disconnected:
            raise PlatformError("DISCONNECTED", "Unity MCP 调用失败；未确认任何效果。")
        return {"success": False, "error": "TARGET_NOT_FOUND_OR_AMBIGUOUS"}

    def capture(self, file_name: str) -> dict[str, Any]:
        return {"ref": f"mock://{file_name}", "captured": True}


def _service(
    project_root: Path,
    registry: ContractRegistry,
    probe: UnityReadinessProbe,
    executor: _FailureExecutor,
) -> FrameworkService:
    return FrameworkService(
        registry=registry,
        store=FrameworkStore(":memory:"),
        adapter=FakeAdapter.from_project_samples(project_root),
        software_probes={"unity_write": probe},
        template_root=project_root / "templates" / "unity",
        template_executor_factory=lambda template: executor,
        template_actions=frozenset({"unity.object.rename"}),
    )


def _probe(connector: _FlakyConnector) -> UnityReadinessProbe:
    return UnityReadinessProbe(
        connector,
        candidate_id="unity.p4.failure-probe",
        expected_version=VERSION,
        expected_project_root=SAMPLE_PROJECT,
        read_only=True,
        retry_backoff_seconds=0.0,
    )


def _run_failure_probe(service: FrameworkService) -> dict[str, Any]:
    envelope = P4._call(service, FAILURE_PROBE, "p4-probe-test-01")
    return P4._summarise(FAILURE_PROBE, envelope)


def test_transient_connection_error_is_retried_and_action_failure_recorded(project_root, registry):
    connector = _FlakyConnector(failures=1)
    executor = _FailureExecutor()
    service = _service(project_root, registry, _probe(connector), executor)
    try:
        summary = _run_failure_probe(service)
    finally:
        service.close()

    assert connector.calls == 2, "连接类错误应重试一次"
    assert summary["status"] == "failed", "重试成功后应继续执行并记录动作失败，而不是 paused"
    assert len(summary["failed_attempts"]) == 1
    assert summary["readiness_probe"] == {
        "attempts": 2,
        "connection_error": False,
        "connection_error_code": None,
    }
    assert "UNITY_DISCONNECTED" not in [item["code"] for item in summary["issues"]]

    verdict = P4._failure_probe_verdict(summary)
    assert verdict["ok"] is True
    assert verdict["reason"] == "action_failure"
    assert verdict["probe_attempts"] == 2


def test_connection_error_after_retries_cannot_look_like_recorded_failure(project_root, registry):
    connector = _FlakyConnector(failures=99)
    executor = _FailureExecutor(disconnected=True)
    service = _service(project_root, registry, _probe(connector), executor)
    try:
        summary = _run_failure_probe(service)
    finally:
        service.close()

    assert connector.calls == 2, "两次都失败时应停止重试并判连接错误"
    assert summary["readiness_probe"]["attempts"] == 2
    assert summary["readiness_probe"]["connection_error"] is True
    assert summary["readiness_probe"]["connection_error_code"] == "handshake_failed"
    assert any(item["code"] == "UNITY_DISCONNECTED" for item in summary["issues"])

    # 编排器可能把断连也记成一次 failed_attempt；它不能因此算"动作失败被记录"。
    assert summary["status"] == "failed"
    assert summary["failed_attempts"]

    verdict = P4._failure_probe_verdict(summary)
    assert verdict["ok"] is False
    assert verdict["reason"] == "connection_error"
    assert verdict["connection_error_code"] == "handshake_failed"
