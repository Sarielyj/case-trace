from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

from teaching_platform.evidence.store import EvidenceStore

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "run_unity_p2_action.py"
_SPEC = importlib.util.spec_from_file_location("run_unity_p2_action", _SCRIPT_PATH)
_MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC is not None and _SPEC.loader is not None
_SPEC.loader.exec_module(_MODULE)
P2ActionRunner = _MODULE.P2ActionRunner
select_p2_candidate = _MODULE.select_p2_candidate


class FakeSetupClient:
    def __init__(self, missing: set[str] | None = None, duplicates: set[str] | None = None) -> None:
        self.missing = set(missing or ())
        self.duplicates = set(duplicates or ())
        self.calls: list[tuple[str, dict]] = []

    async def call(self, tool_name: str, arguments: dict) -> dict:
        self.calls.append((tool_name, arguments))
        if tool_name == "find_gameobjects":
            name = arguments["search_term"]
            if name in self.duplicates:
                return {"success": True, "data": {"instanceIDs": [1, 2]}}
            return {"success": True, "data": {"instanceIDs": [] if name in self.missing else [1]}}
        if tool_name == "manage_gameobject":
            self.missing.discard(arguments["name"])
            return {"success": True, "data": {"name": arguments["name"]}}
        return {"success": True, "data": {"path": "Assets/Scenes/SampleScene.unity"}}


class FakeConnector:
    def __init__(
        self,
        rejection_codes: dict[str, str] | None = None,
        screenshot_dir: Path | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.screenshot_dir = screenshot_dir
        self.rejection_codes = rejection_codes or {
            "wrong_target": "TARGET_NOT_ALLOWED",
            "illegal_parameter": "INVALID_TRANSFORM_VALUE",
            "wrong_precondition": "PRECONDITION_MISMATCH",
        }
        self.state = {
            "target_name": "P2Target",
            "position": [0.0, 0.0, 0.0],
            "target_screen_point": [320.0, 240.0, 12.0],
            "others": {"P2Sentinel": [5.0, 0.0, 0.0]},
            "inspector_open": False,
            "active_scene": "Assets/Scenes/SampleScene.unity",
            "is_dirty": False,
        }

    async def call_p2_tool(self, tool_name: str, arguments: dict) -> dict:
        self.calls.append((tool_name, arguments))
        if tool_name == "teaching_read_state":
            return {"success": True, "data": self.state.copy()}
        if tool_name == "teaching_set_inspector":
            self.state["inspector_open"] = arguments["open"]
            return {"success": True, "data": {"inspector_open": arguments["open"]}}
        if tool_name == "teaching_capture_scene":
            relative = f"Assets/Screenshots/{arguments['file_name']}"
            if self.screenshot_dir is not None:
                target = self.screenshot_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(f"png:{arguments['file_name']}".encode("utf-8"))
            return {"success": True, "data": {"path": relative}}
        if tool_name == "teaching_set_position":
            self.state["position"] = [arguments["x"], arguments["y"], arguments["z"]]
            self.state["target_screen_point"] = [
                320.0 + arguments["x"] * 50.0,
                240.0 + arguments["y"] * 50.0,
                12.0,
            ]
            self.state["is_dirty"] = True
            return {
                "success": True,
                "data": {
                    "success": True,
                    "event_received": True,
                    "position": self.state["position"],
                },
            }
        raise AssertionError(tool_name)

    async def call_p2_rejection_test(self, case: str, arguments: dict) -> dict:
        self.calls.append((f"rejection:{case}", arguments))
        return {
            "tool_invoked": True,
            "success": False,
            "code": self.rejection_codes[case],
            "error": f"expected rejection: {case}",
        }


SETTLED_EDITOR_STATE = {
    "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
    "assets": {"is_updating": False, "external_changes_dirty": False},
    "advice": {"ready_for_tools": True},
    "staleness": {"is_stale": False},
}


def _preflight(status: str = "ready", *, editor_state: dict | None = None) -> dict:
    return {
        "status": status,
        "candidate_id": "unity.p2.isolated",
        "binding": {"session_id": "session-1"},
        "scene": {"success": True, "data": {"path": "Assets/Scenes/SampleScene.unity"}},
        "editor_state": dict(SETTLED_EDITOR_STATE) if editor_state is None else editor_state,
    }


def test_p2_candidate_selector_requires_exact_isolated_write_candidate(project_root):
    candidate = select_p2_candidate(project_root)

    assert candidate.candidate_id == "unity.p2.isolated"
    assert candidate.configuration["write_scope"] == {
        "target_name": "P2Target",
        "action": "set_local_position",
        "max_calls_per_grant": 1,
    }


def test_runner_executes_single_transform_and_persists_closed_loop(tmp_path, project_root):
    connector = FakeConnector(screenshot_dir=tmp_path)
    setup = FakeSetupClient(missing={"P2Target", "P2Sentinel"})
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    runner = P2ActionRunner(
        connector=connector,
        setup_client=setup,
        project_root=str(tmp_path),
        preflight_report=_preflight(),
        evidence_store=store,
        action_id="test-action",
    )

    report = asyncio.run(runner.run())
    rows = store.list_action("test-action")
    store.close()

    assert report["status"] == "passed", report
    assert [tool for tool, args in connector.calls].count("teaching_set_position") == 1
    assert {row["stage"] for row in rows} >= {
        "request",
        "pre_state",
        "result",
        "post_state",
        "screenshot_refs",
        "screenshot_files",
        "observation_started",
        "observation_stopped",
        "verification",
        "rejection_wrong_target",
        "rejection_illegal_parameter",
        "rejection_wrong_precondition",
    }
    verification = next(row["payload"] for row in rows if row["stage"] == "verification")
    assert verification["passed"] is True
    assert len([call for call in setup.calls if call[0] == "manage_gameobject"]) == 2


def test_runner_does_not_duplicate_or_mutate_ambiguous_existing_target(tmp_path):
    connector = FakeConnector()
    setup = FakeSetupClient(duplicates={"P2Target"})
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    runner = P2ActionRunner(
        connector=connector,
        setup_client=setup,
        project_root="D:/Example/Unity/TeachingProject",
        preflight_report=_preflight(),
        evidence_store=store,
        action_id="duplicate-target",
    )

    report = asyncio.run(runner.run())
    store.close()

    assert report["status"] == "failed"
    assert not [call for call in setup.calls if call[0] == "manage_gameobject"]
    assert not [call for call in connector.calls if call[0] == "teaching_set_position"]


@pytest.mark.parametrize("status", ["stale", "compiling", "editor_closed"])
def test_runner_non_ready_preflight_stops_before_any_unity_tool_call(tmp_path, status):
    connector = FakeConnector()
    setup = FakeSetupClient(missing={"P2Target", "P2Sentinel"})
    store = EvidenceStore(tmp_path / f"{status}.sqlite3")
    runner = P2ActionRunner(
        connector=connector,
        setup_client=setup,
        project_root="D:/Example/Unity/TeachingProject",
        preflight_report=_preflight(status),
        evidence_store=store,
        action_id=f"non-ready-{status}",
    )

    report = asyncio.run(runner.run())
    store.close()

    assert report["status"] == "failed"
    assert setup.calls == []
    assert connector.calls == []


def test_runner_rejects_wrong_structured_rejection_code(tmp_path):
    connector = FakeConnector(rejection_codes={"wrong_target": "PRECONDITION_MISMATCH"})
    setup = FakeSetupClient()
    store = EvidenceStore(tmp_path / "wrong-code.sqlite3")
    runner = P2ActionRunner(
        connector=connector,
        setup_client=setup,
        project_root="D:/Example/Unity/TeachingProject",
        preflight_report=_preflight(),
        evidence_store=store,
        action_id="wrong-code",
    )

    report = asyncio.run(runner.run())
    store.close()

    assert report["status"] == "verification_failed"
    assert report["rejection_tests"]["wrong_target"]["passed"] is False


def test_runner_refuses_to_start_when_editor_has_unsettled_external_changes(tmp_path):
    connector = FakeConnector()
    setup = FakeSetupClient(missing={"P2Target", "P2Sentinel"})
    store = EvidenceStore(tmp_path / "unsettled.sqlite3")
    dirty_state = {
        "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
        "assets": {"is_updating": False, "external_changes_dirty": True},
        "advice": {"ready_for_tools": True},
        "staleness": {"is_stale": False},
    }
    runner = P2ActionRunner(
        connector=connector,
        setup_client=setup,
        project_root="D:/Example/Unity/TeachingProject",
        preflight_report=_preflight(editor_state=dirty_state),
        evidence_store=store,
        action_id="unsettled",
    )

    report = asyncio.run(runner.run())
    rows = store.list_action("unsettled")
    store.close()

    assert report["status"] == "failed"
    assert report["failed_after_stage"] == "preflight"
    assert "settle_unity_editor.py" in report["error"]["error"]
    assert setup.calls == []
    assert connector.calls == []
    failure = next(row["payload"] for row in rows if row["stage"] == "runner_failure")
    assert failure["error_code"] == "runner_error"


def test_runner_refuses_to_start_when_editor_state_is_unknown(tmp_path):
    connector = FakeConnector()
    setup = FakeSetupClient(missing={"P2Target", "P2Sentinel"})
    store = EvidenceStore(tmp_path / "unknown-state.sqlite3")
    preflight = _preflight()
    preflight.pop("editor_state")
    runner = P2ActionRunner(
        connector=connector,
        setup_client=setup,
        project_root="D:/Example/Unity/TeachingProject",
        preflight_report=preflight,
        evidence_store=store,
        action_id="unknown-state",
    )

    report = asyncio.run(runner.run())
    store.close()

    assert report["status"] == "failed"
    assert "editor_state" in report["error"]["error"]
    assert setup.calls == []
    assert connector.calls == []


def test_error_payload_keeps_underlying_tool_detail():
    from teaching_platform.connectors.unity_mcp import UnityConnectionError

    exc = UnityConnectionError("Unity P2 工具调用失败。", "tool_call_failed", detail="stage=p2:x | ValueError: boom")
    payload = _MODULE._error_payload(exc)

    assert payload["error_code"] == "tool_call_failed"
    assert payload["detail"] == "stage=p2:x | ValueError: boom"


class _FlakySetupClient:
    """首次调用返回"命令已派发但插件重连"，用于验证重新绑定后的重试。"""

    def __init__(self, success_payload: dict, *, fail_calls: int = 1) -> None:
        self.success_payload = success_payload
        self.fail_calls = fail_calls
        self.calls: list[tuple[str, dict]] = []

    async def call(self, tool_name: str, arguments: dict) -> dict:
        self.calls.append((tool_name, arguments))
        if len(self.calls) <= self.fail_calls:
            return {
                "success": False,
                "message": None,
                "error": "Unity plugin session 0ed9b3f1 disconnected while awaiting command_result",
                "data": None,
                "hint": "retry",
            }
        return self.success_payload


class _ReadyProbe:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id

    async def inspect(self) -> dict:
        return {
            "status": "ready",
            "instance": {
                "id": "unity-p2-action@73f81306a9b9e675",
                "session_id": self.session_id,
                "unity_version": "2022.3.62f3c1",
            },
            "editor_state": dict(SETTLED_EDITOR_STATE),
        }


def _runner_for_recovery(tmp_path, setup_client, connector) -> object:
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    return P2ActionRunner(
        connector=connector,
        setup_client=setup_client,
        project_root=str(tmp_path),
        preflight_report=_preflight(),
        evidence_store=store,
        action_id="recovery-action",
    )


def test_setup_call_rebinds_session_and_retries_after_lost_receipt(tmp_path):
    connector = FakeConnector(screenshot_dir=tmp_path)
    connector.endpoint = "http://127.0.0.1:8080/mcp"
    connector.expected_project_root = str(tmp_path)
    connector.expected_version = "2022.3.62f3c1"
    connector.expected_instance_name = "unity-p2-action"
    connector.expected_server_name = "mcp-for-unity-server"
    connector.expected_server_version = "3.0.2"
    connector.expected_session_id = "old-session"
    setup = _FlakySetupClient({"success": True, "data": {"path": "Assets/Scenes/SampleScene.unity"}})
    runner = _runner_for_recovery(tmp_path, setup, connector)
    runner._fresh_probe = lambda: _ReadyProbe("new-session")

    payload = asyncio.run(
        runner._call_setup_with_recovery("manage_scene", {"action": "save"})
    )

    assert payload["success"] is True
    assert connector.expected_session_id == "new-session"
    assert [tool for tool, args in setup.calls] == ["manage_scene", "manage_scene"]
    assert "connection_rebound" in {row["stage"] for row in runner.evidence_store.list_action("recovery-action")}


def test_setup_call_stops_after_repeated_reloads(tmp_path):
    connector = FakeConnector(screenshot_dir=tmp_path)
    connector.expected_session_id = "old-session"
    setup = _FlakySetupClient({"success": True}, fail_calls=99)
    runner = _runner_for_recovery(tmp_path, setup, connector)
    runner._fresh_probe = lambda: _ReadyProbe("new-session")

    payload = asyncio.run(
        runner._call_setup_with_recovery("manage_scene", {"action": "save"}, attempts=2)
    )

    assert payload["success"] is False
    assert "disconnected while awaiting command_result" in payload["error"]
    assert len(setup.calls) == 2


class _SessionDroppingConnector(FakeConnector):
    """首次读状态时会话已被域重载替换，重试后可用。"""

    def __init__(self, screenshot_dir: Path | None = None) -> None:
        super().__init__(screenshot_dir=screenshot_dir)
        self.expected_session_id = "old-session"
        self.dropped = 0

    async def call_p2_tool(self, tool_name: str, arguments: dict) -> dict:
        if tool_name == "teaching_read_state" and self.dropped == 0:
            self.dropped += 1
            raise _MODULE.UnityConnectionError("Unity MCP 会话不匹配。", "session_mismatch")
        return await super().call_p2_tool(tool_name, arguments)


def test_read_call_rebinds_when_session_was_replaced_by_reload(tmp_path):
    connector = _SessionDroppingConnector(screenshot_dir=tmp_path)
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    runner = P2ActionRunner(
        connector=connector,
        setup_client=FakeSetupClient(),
        project_root=str(tmp_path),
        preflight_report=_preflight(),
        evidence_store=store,
        action_id="read-recovery",
    )
    runner._fresh_probe = lambda: _ReadyProbe("new-session")

    raw, state = asyncio.run(runner._state())

    assert raw["success"] is True
    assert state["target_name"] == "P2Target"
    assert connector.expected_session_id == "new-session"
    assert connector.dropped == 1
