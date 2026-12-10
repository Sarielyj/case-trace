from __future__ import annotations

from pathlib import Path

import pytest

from teaching_platform.adapters.unity import UnityReadOnlyAdapter
from teaching_platform.connectors.readiness import (
    READ_ONLY_ISSUE_CODE,
    UNITY_WRITE_ACTIONS,
    UnityReadinessProbe,
    normalize_unity_readiness,
)
from teaching_platform.connectors.unity_mcp import UnityConnectionError
from teaching_platform.core.errors import PlatformError

PROJECT_ROOT = r"D:\Example\Unity\TeachingProject"
VERSION = "2022.3.62f3c1"


def _report(*, status: str = "ready", connected: bool = True, bound: bool = True) -> dict:
    return {
        "status": status,
        "connected": connected,
        "bound": bound,
        "project_root": PROJECT_ROOT,
        "instance": {
            "id": "unity-p2-action@73f81306a9b9e675",
            "unity_version": VERSION,
            "session_id": "8f0c1d2e-1111-4222-8333-944455556666",
        },
        "binding": {"project_root": PROJECT_ROOT, "unity_version": VERSION},
        "editor_state": {
            "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
            "assets": {"external_changes_dirty": False},
            "advice": {"ready_for_tools": True},
        },
        "scene": {"path": "Assets/Scenes/SampleScene.unity"},
    }


def _normalize(report=None, *, read_only: bool = True, error: str | None = None) -> dict:
    return normalize_unity_readiness(
        report,
        candidate_id="unity.p2.isolated",
        expected_version=VERSION,
        expected_project_root=PROJECT_ROOT,
        read_only=read_only,
        error=error,
    )


def test_ready_editor_keeps_write_gate_closed_while_read_only():
    result = _normalize(_report())

    assert result["status"] == "ready"
    assert result["connected"] is True
    assert result["bound"] is True
    assert result["identity_verified"] is True
    assert result["read_only"] is True
    assert result["write_gate"] == {
        "allowed": False,
        "code": "SCOPE_DENIED",
        "message": result["write_gate"]["message"],
    }
    assert result["editor"]["active_scene"] == "Assets/Scenes/SampleScene.unity"
    assert result["editor"]["session_id"] == "8f0c1d2e-1111-4222-8333-944455556666"
    assert [item["code"] for item in result["issues"]] == [READ_ONLY_ISSUE_CODE]
    assert [item["action_id"] for item in result["capabilities"]] == list(UNITY_WRITE_ACTIONS)
    assert {item["status"] for item in result["capabilities"]} == {"unsupported"}
    assert {item["native_write"] for item in result["capabilities"]} == {False}


def test_active_scene_dict_payload_is_flattened_to_a_path():
    report = _report()
    report["scene"] = {"active_scene": {"path": "Assets/Scenes/SampleScene.unity", "guid": "abc"}}

    assert _normalize(report)["editor"]["active_scene"] == "Assets/Scenes/SampleScene.unity"


def test_disconnected_editor_is_reported_as_disconnected_not_write_denied():
    result = _normalize({"status": "editor_closed", "connected": False, "bound": False})

    assert result["write_gate"]["code"] == "DISCONNECTED"
    assert result["identity_verified"] is False
    assert "UNITY_DISCONNECTED" in [item["code"] for item in result["issues"]]


def test_probe_error_degrades_to_unknown_state_and_keeps_reason():
    result = _normalize(None, error="connection_rejected: 无法连接 MCP 服务")

    assert result["status"] == "unknown"
    assert result["write_gate"]["code"] == "DISCONNECTED"
    assert any("无法连接 MCP 服务" in item["message"] for item in result["issues"])


def test_version_and_project_mismatch_are_reported():
    report = _report()
    report["instance"]["unity_version"] = "2021.3.1f1"
    report["project_root"] = r"D:\Example\Unity\Text"

    codes = [item["code"] for item in _normalize(report)["issues"]]

    assert "UNITY_VERSION_MISMATCH" in codes
    assert "UNITY_PROJECT_MISMATCH" in codes


def test_unsettled_editor_blocks_the_write_gate_before_the_read_only_stage():
    result = _normalize(_report(status="compiling"))

    assert result["write_gate"]["code"] == "NOT_READY"
    assert "UNITY_NOT_SETTLED" in [item["code"] for item in result["issues"]]


def test_probe_wraps_connection_errors_into_unknown_state():
    class FailingConnector:
        async def inspect(self):
            raise UnityConnectionError("无法连接 MCP 服务", "connection_lost", detail="stage=probe")

    probe = UnityReadinessProbe(
        FailingConnector(),
        candidate_id="unity.p2.isolated",
        expected_version=VERSION,
        expected_project_root=PROJECT_ROOT,
    )
    result = probe()

    assert result["status"] == "unknown"
    assert result["connected"] is False
    assert any("stage=probe" in item["message"] for item in result["issues"])


def test_read_only_adapter_refuses_writes_without_touching_the_probe():
    def probe():  # pragma: no cover - 只读拒绝不应触发探针
        raise AssertionError("只读阶段的拒绝不应触发连接探针")

    adapter = UnityReadOnlyAdapter(
        probe,
        candidate_id="unity.p2.isolated",
        expected_version=VERSION,
        expected_project_root=PROJECT_ROOT,
    )

    assert adapter.supports_recipe("recipe-transform-v1") is False
    with pytest.raises(PlatformError) as info:
        adapter.validate_steps("task-1", [])
    assert info.value.code == "SCOPE_DENIED"
    assert info.value.side_effect_state == "not_started"
    assert any(item["code"] == READ_ONLY_ISSUE_CODE for item in info.value.details)


def test_read_only_adapter_reports_probe_result_without_writing():
    adapter = UnityReadOnlyAdapter(
        _report,
        candidate_id="unity.p2.isolated",
        expected_version=VERSION,
        expected_project_root=PROJECT_ROOT,
    )
    described = adapter.describe()

    assert described["status"] == "ready"
    receipt = adapter.execute("task-1", "segment-1", {"steps": []}, None)
    assert receipt["state"] == "failed"
    assert receipt["side_effect_state"] == "absent"


def test_adapter_describe_degrades_when_probe_raises():
    def probe():
        raise RuntimeError("boom")

    adapter = UnityReadOnlyAdapter(
        probe,
        candidate_id="unity.p2.isolated",
        expected_version=VERSION,
        expected_project_root=PROJECT_ROOT,
    )
    described = adapter.describe()

    assert described["status"] == "unknown"
    assert described["write_gate"]["code"] == "NOT_READY"


def test_default_service_registers_unity_readiness_probe(project_root: Path):
    from teaching_platform.core.service import create_default_service

    service = create_default_service(project_root)
    try:
        assert "unity" in service.adapters.families
        assert service.has_software_probe("unity") is True
        assert service.adapters.get("unity").app_family == "unity"
    finally:
        service.close()

    simulated = create_default_service(project_root, software_mode="simulation")
    try:
        assert "unity" not in simulated.adapters.families
    finally:
        simulated.close()
