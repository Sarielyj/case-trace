from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import check_unity_readiness as check  # noqa: E402

from teaching_platform.core.errors import PlatformError  # noqa: E402


class _Adapter:
    def __init__(self, code: str = "SCOPE_DENIED") -> None:
        self.code = code

    def write_refusal(self) -> PlatformError:
        return PlatformError(
            self.code,
            "只读阶段拒绝写入。",
            side_effect_state="not_started",
            retry_policy="after_fix",
            details=[{"code": "UNITY_WRITE_READ_ONLY_STAGE", "field": "write", "message": "只读阶段拒绝写入。"}],
        )


class _Adapters:
    def __init__(self, adapter) -> None:
        self._adapter = adapter

    def get(self, family: str):
        return self._adapter


class _Service:
    def __init__(self, *, connected: bool = True, readiness: dict | None = None, adapter=None) -> None:
        self.adapters = _Adapters(adapter if adapter is not None else _Adapter())
        self._connected = connected
        self._readiness = readiness
        self.closed = False

    def has_software_probe(self, family: str) -> bool:
        return self._readiness is not None

    def software_readiness(self, family: str) -> dict:
        return dict(self._readiness or {})

    def call_tool(self, name: str, payload: dict) -> dict:
        return {
            "outcome": "ok",
            "data": {
                "capability_revision": 1,
                "connected": self._connected,
                "session_id": "unity:a183007c-1ddf-4924-b451-b35d0cdee39d",
                "session_generation": 1,
                "capabilities": [],
                "issues": [],
            },
        }

    def close(self) -> None:
        self.closed = True


def _readiness(**overrides) -> dict:
    data = {
        "status": "ready",
        "connected": True,
        "bound": True,
        "identity_verified": True,
        "editor": {"active_scene": "Assets/Scenes/SampleScene.unity"},
    }
    data.update(overrides)
    return data


def _factory(service: _Service):
    return lambda root: service


def test_check_passes_on_verified_editor_and_read_only_refusal(tmp_path: Path):
    service = _Service(readiness=_readiness())
    out = tmp_path / "evidence.json"

    code = check.main(["--root", str(tmp_path), "--out", str(out)], service_factory=_factory(service))

    assert code == 0
    assert service.closed is True
    evidence = json.loads(out.read_text(encoding="utf-8"))
    assert evidence["passed"] is True
    assert evidence["verdict"] == {
        "editor_identified": True,
        "capability_check_passed": True,
        "write_refused": True,
        "read_only_stage": True,
        "editor_status": "ready",
    }
    assert evidence["write_refusal"]["code"] == "SCOPE_DENIED"
    assert evidence["write_refusal"]["details"][0]["code"] == "UNITY_WRITE_READ_ONLY_STAGE"


def test_check_fails_when_editor_identity_is_not_verified(tmp_path: Path):
    service = _Service(readiness=_readiness(status="unknown", connected=False, bound=False, identity_verified=False))
    out = tmp_path / "evidence.json"

    code = check.main(["--root", str(tmp_path), "--out", str(out)], service_factory=_factory(service))

    assert code == 2
    evidence = json.loads(out.read_text(encoding="utf-8"))
    assert evidence["passed"] is False
    assert evidence["verdict"]["editor_identified"] is False
    assert evidence["verdict"]["editor_status"] == "unknown"


def test_check_fails_when_service_reports_not_connected(tmp_path: Path):
    service = _Service(connected=False, readiness=_readiness())
    out = tmp_path / "evidence.json"

    code = check.main(["--root", str(tmp_path), "--out", str(out)], service_factory=_factory(service))

    assert code == 2
    evidence = json.loads(out.read_text(encoding="utf-8"))
    assert evidence["verdict"]["capability_check_passed"] is False


def test_check_records_non_read_only_refusal_as_not_read_only_stage(tmp_path: Path):
    service = _Service(readiness=_readiness(), adapter=_Adapter(code="NOT_READY"))
    out = tmp_path / "evidence.json"

    code = check.main(["--root", str(tmp_path), "--out", str(out)], service_factory=_factory(service))

    assert code == 2
    evidence = json.loads(out.read_text(encoding="utf-8"))
    assert evidence["verdict"]["write_refused"] is True
    assert evidence["verdict"]["read_only_stage"] is False


def test_write_refusal_reports_missing_adapter():
    service = _Service(readiness=_readiness())
    service.adapters = _Adapters(None)

    refusal = check.write_refusal(service, "unity")

    assert refusal["code"] == "UNSUPPORTED_CAPABILITY"


def test_evaluate_requires_contract_shaped_capabilities():
    evidence = {
        "tool_outcome": "error",
        "capabilities": {"connected": True},
        "readiness": _readiness(),
        "write_refusal": {"code": "SCOPE_DENIED"},
    }

    verdict, passed = check.evaluate(evidence)

    assert passed is False
    assert verdict["capability_check_passed"] is False


@pytest.mark.parametrize("code", ["SCOPE_DENIED", "NOT_READY", "DISCONNECTED", "VERSION_MISMATCH", "UNKNOWN"])
def test_refusal_code_allow_list(code: str):
    assert code in check.REFUSAL_CODES
