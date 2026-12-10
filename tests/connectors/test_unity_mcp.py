from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from teaching_platform.connectors.manager import ConnectionManager
from teaching_platform.connectors.unity_mcp import (
    UnityConnectionError,
    editor_settled_problems,
    format_exception_detail,
    UnityMCPConnector,
    classify_editor_status,
    create_local_http_client,
    parse_instances_payload,
    validate_server_info,
    validate_session_continuity,
    validate_binding,
    validate_local_endpoint,
    validate_p2_tool_call,
    validate_p2_rejection_test,
    _structured_tool_response,
)


def test_local_endpoint_rejects_non_loopback_hosts():
    assert validate_local_endpoint("http://127.0.0.1:8080/mcp") == "http://127.0.0.1:8080/mcp"

    with pytest.raises(UnityConnectionError) as error:
        validate_local_endpoint("http://192.168.1.20:8080/mcp")
    assert error.value.code == "non_local_endpoint"

    with pytest.raises(UnityConnectionError) as hostname:
        validate_local_endpoint("http://localhost:8080/mcp")
    assert hostname.value.code == "non_local_endpoint"


def test_local_http_client_does_not_use_environment_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.10:3128")
    client = create_local_http_client(1)
    try:
        assert client._trust_env is False
    finally:
        asyncio.run(client.aclose())


def test_instances_payload_must_have_a_well_formed_session_list():
    assert parse_instances_payload({"instance_count": 0, "instances": []}) == []

    for malformed in ({"instance_count": 0}, {"instance_count": 2, "instances": []}):
        with pytest.raises(UnityConnectionError) as error:
            parse_instances_payload(malformed)
        assert error.value.code == "handshake_failed"


def test_server_info_must_match_registered_server_version():
    validate_server_info("mcp-for-unity-server", "3.0.2", "mcp-for-unity-server", "3.0.2")

    with pytest.raises(UnityConnectionError) as error:
        validate_server_info("mcp-for-unity-server", "4.0.0", "mcp-for-unity-server", "3.0.2")
    assert error.value.code == "version_mismatch"


def test_binding_rejects_session_changes_during_read_only_preflight():
    original = {"id": "Text@abc123", "session_id": "session-1"}
    validate_session_continuity(original, {"id": "Text@abc123", "session_id": "session-1"})

    with pytest.raises(UnityConnectionError) as error:
        validate_session_continuity(original, {"id": "Text@abc123", "session_id": "session-2"})
    assert error.value.code == "wrong_session"


@pytest.mark.parametrize(
    ("instances", "project", "state", "expected"),
    [
        ([], None, None, "editor_closed"),
        ([{"id": "Unity@abc"}], {"data": {}}, {"data": {}}, "project_not_open"),
        (
            [{"id": "Unity@abc"}],
            {"data": {"projectRoot": "D:/Project"}},
            {"data": {"compilation": {"is_compiling": True}}},
            "compiling",
        ),
        (
            [{"id": "Unity@abc"}],
            {"data": {"projectRoot": "D:/Project"}},
            {"data": {"advice": {"ready_for_tools": False}, "staleness": {"is_stale": True}}},
            "stale",
        ),
        (
            [{"id": "Unity@abc"}],
            {"data": {"projectRoot": "D:/Project"}},
            {"data": {"advice": {"ready_for_tools": True}, "staleness": {"is_stale": False}}},
            "ready",
        ),
    ],
)
def test_editor_status_distinguishes_required_read_only_states(instances, project, state, expected):
    assert classify_editor_status(instances, project, state) == expected


def test_binding_requires_exact_project_version_and_session():
    instance = {
        "id": "Text@abc123",
        "unity_version": "2022.3.62f3c1",
        "session_id": "session-1",
    }
    state = {"data": {"unity": {"instance_id": "Text@abc123", "unity_version": "2022.3.62f3c1"}}}
    project = {"data": {"projectRoot": "D:/Example/Unity/Text", "unityVersion": "2022.3.62f3c1"}}

    binding = validate_binding(
        instance,
        state,
        project,
        expected_project_root="D:\\chengxu\\Unity\\Text",
        expected_version="2022.3.62f3c1",
        expected_session_id="session-1",
    )

    assert binding["instance_id"] == "Text@abc123"
    assert binding["session_id"] == "session-1"
    assert binding["project_root"] == "D:/Example/Unity/Text"

    with pytest.raises(UnityConnectionError) as wrong_project:
        validate_binding(
            instance,
            state,
            project,
            expected_project_root="D:/Other",
            expected_version="2022.3.62f3c1",
        )
    assert wrong_project.value.code == "wrong_project"

    with pytest.raises(UnityConnectionError) as wrong_session:
        validate_binding(
            instance,
            state,
            project,
            expected_project_root="D:/Example/Unity/Text",
            expected_version="2022.3.62f3c1",
            expected_session_id="another-session",
        )
    assert wrong_session.value.code == "wrong_session"

    wrong_state = {"data": {"unity": {"instance_id": "Other@abc", "unity_version": "2022.3.62f3c1"}}}
    with pytest.raises(UnityConnectionError) as mismatched_state:
        validate_binding(
            instance,
            wrong_state,
            project,
            expected_project_root="D:/Example/Unity/Text",
            expected_version="2022.3.62f3c1",
        )
    assert mismatched_state.value.code == "wrong_session"


def test_catalog_selects_registered_community_unity_read_connection(project_root):
    manager = ConnectionManager.from_catalog(project_root / "connection_catalog")

    selected, reasons = manager.select("unity", "2022.3.62f3c1", {"read", "scene_read"})

    assert selected is not None
    assert selected.candidate_id == "unity.coplay.local"
    assert selected.source == "community"
    assert selected.configuration["transport"] == "streamable_http"
    assert reasons[selected.candidate_id] == "eligible"

    write_candidate, write_reasons = manager.select(
        "unity", "2022.3.62f3c1", {"read", "scene_read", "transform_write"}
    )
    assert write_candidate is not None
    assert write_candidate.candidate_id == "unity.p2.isolated"
    assert write_candidate.configuration["write_scope"]["target_name"] == "P2Target"
    assert write_reasons[write_candidate.candidate_id] == "eligible"


def test_failed_local_handshake_is_rejected():
    connector = UnityMCPConnector(
        endpoint="http://127.0.0.1:1/mcp",
        expected_project_root="D:/Example/Unity/Text",
        expected_version="2022.3.62f3c1",
        expected_instance_name="Text",
        expected_server_name="mcp-for-unity-server",
        expected_server_version="3.0.2",
        timeout=1,
    )

    with pytest.raises(UnityConnectionError) as error:
        asyncio.run(connector.inspect())

    assert error.value.code == "handshake_failed"


def test_p2_connector_allows_only_bounded_transform_tool_calls():
    valid = {
        "target_name": "P2Target",
        "expected_x": 0.0,
        "expected_y": 0.0,
        "expected_z": 0.0,
        "x": 1.0,
        "y": 2.0,
        "z": 3.0,
    }
    validate_p2_tool_call("teaching_set_position", valid)

    for tool_name, arguments in (
        ("execute_code", {}),
        ("teaching_set_position", {**valid, "target_name": "Other"}),
        ("teaching_set_position", {**valid, "x": float("inf")}),
        ("teaching_set_position", {**valid, "y": 11.0}),
        ("teaching_set_position", {**valid, "unity_instance": "other"}),
    ):
        with pytest.raises(UnityConnectionError):
            validate_p2_tool_call(tool_name, arguments)


def test_p2_rejection_tests_are_limited_to_predefined_safe_cases():
    base = {
        "target_name": "P2Target",
        "expected_x": 0.0,
        "expected_y": 0.0,
        "expected_z": 0.0,
        "x": 1.0,
        "y": 2.0,
        "z": 3.0,
    }
    validate_p2_rejection_test("wrong_target", {**base, "target_name": "P2Sentinel"})
    validate_p2_rejection_test("illegal_parameter", {**base, "x": 11.0})
    validate_p2_rejection_test(
        "wrong_precondition",
        {**base, "expected_x": -9.0, "expected_y": -9.0, "expected_z": -9.0},
    )

    with pytest.raises(UnityConnectionError):
        validate_p2_rejection_test("delete_all", base)
    with pytest.raises(UnityConnectionError):
        validate_p2_rejection_test("wrong_target", {**base, "target_name": "AnythingElse"})


def test_rejection_result_marks_invocation_only_for_received_structured_content():
    structured = SimpleNamespace(
        isError=False,
        structuredContent={"success": False, "code": "TARGET_NOT_ALLOWED"},
    )
    no_structure = SimpleNamespace(isError=True, structuredContent=None)

    assert _structured_tool_response(structured, mark_tool_invoked=True) == {
        "success": False,
        "code": "TARGET_NOT_ALLOWED",
        "tool_invoked": True,
    }
    assert _structured_tool_response(no_structure, mark_tool_invoked=True) is None


def test_editor_settled_problems_lists_pending_import_and_compilation():
    assert editor_settled_problems(
        {
            "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
            "assets": {"is_updating": False, "external_changes_dirty": False},
        }
    ) == []
    assert editor_settled_problems(
        {
            "compilation": {"is_compiling": True, "is_domain_reload_pending": True},
            "assets": {"is_updating": True, "external_changes_dirty": True},
        }
    ) == ["is_compiling", "is_domain_reload_pending", "is_updating", "external_changes_dirty"]
    assert editor_settled_problems({"data": {"assets": {"external_changes_dirty": True}}}) == [
        "external_changes_dirty"
    ]


def test_format_exception_detail_flattens_exception_groups():
    try:
        try:
            raise ValueError("boom")
        except ValueError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as outer:
        group = ExceptionGroup("unhandled errors in a TaskGroup", [outer])

    detail = format_exception_detail(group)

    assert "ExceptionGroup" in detail
    assert "RuntimeError: outer" in detail
    assert "ValueError: boom" in detail


def test_connection_error_keeps_optional_detail():
    assert UnityConnectionError("失败", "tool_call_failed").detail == ""
    assert UnityConnectionError("失败", "tool_call_failed", detail="stage=x").detail == "stage=x"


def test_editor_settled_problems_can_ignore_own_save_dirty_flag():
    state = {
        "assets": {"external_changes_dirty": True, "is_updating": False},
        "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
    }

    assert editor_settled_problems(state) == ["external_changes_dirty"]
    assert editor_settled_problems(state, include_external_changes=False) == []


def test_editor_settled_problems_still_blocks_compilation_after_save():
    state = {
        "assets": {"external_changes_dirty": True, "is_updating": True},
        "compilation": {"is_compiling": True, "is_domain_reload_pending": True},
    }

    assert editor_settled_problems(state, include_external_changes=False) == [
        "is_compiling",
        "is_domain_reload_pending",
        "is_updating",
    ]


def test_structured_response_hoists_rejection_code_from_envelope():
    class _Result:
        structuredContent = {
            "success": False,
            "message": None,
            "error": "TARGET_NOT_ALLOWED",
            "data": {"success": False, "code": "TARGET_NOT_ALLOWED", "error": "TARGET_NOT_ALLOWED"},
            "hint": None,
        }

    response = _structured_tool_response(_Result(), mark_tool_invoked=True)

    assert response["code"] == "TARGET_NOT_ALLOWED"
    assert response["tool_invoked"] is True
    assert response["data"]["code"] == "TARGET_NOT_ALLOWED"


def test_structured_response_keeps_existing_top_level_code():
    class _Result:
        structuredContent = {"success": False, "code": "PRECONDITION_MISMATCH", "data": {"code": "IGNORED"}}

    assert _structured_tool_response(_Result())["code"] == "PRECONDITION_MISMATCH"
