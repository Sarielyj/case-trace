from __future__ import annotations

import copy

from teaching_platform.core.client import ContractClient


def test_runtime_validates_all_fixed_contract_cases(registry):
    report = registry.validate_fixed_cases()

    assert report.schema_total == 40
    assert report.schema_matched == 40
    assert report.internal_total == 12
    assert report.internal_matched == 12
    assert report.unexpected == ()


def test_each_public_tool_request_and_response_uses_the_catalog_schema(registry, sample_payload):
    assert len(registry.tool_names) == 11

    for tool_name in registry.tool_names:
        request = sample_payload(f"valid.request.{tool_name}")
        response = sample_payload(f"valid.response.{tool_name}")
        registry.validate_tool_request(tool_name, request)
        registry.validate_tool_response(tool_name, response)


def test_schema_validation_rejects_type_coercion_and_unknown_fields(registry, sample_payload):
    request = sample_payload("valid.request.submit_plan")
    request["expected_control_revision"] = "1"

    try:
        registry.validate_tool_request("submit_plan", request)
    except ValueError as exc:
        assert "expected_control_revision" in str(exc)
    else:
        raise AssertionError("string revision must be rejected")


def test_schema_version_is_not_silently_promoted(registry, sample_payload):
    request = sample_payload("valid.request.get_capabilities")
    request["contract_version"] = "1.0"

    try:
        registry.validate_tool_request("get_capabilities", request)
    except ValueError:
        pass
    else:
        raise AssertionError("unsupported contract version must be rejected")


def test_client_validates_both_outbound_requests_and_inbound_results(registry, sample_payload):
    client = ContractClient(registry)
    request = sample_payload("valid.request.get_capabilities")
    response = sample_payload("valid.response.get_capabilities")

    assert client.prepare_request("get_capabilities", request) is request
    assert client.parse_response("get_capabilities", response) is response


def test_c01_action_schema_rejects_missing_fields_wrong_units_and_unknown_actions(registry):
    action_request = next(
        case["instance"]
        for case in registry.fixed_cases["internal_cases"]
        if case["case_id"] == "internal.action_request"
    )
    schema = {
        "$schema": registry.bundle_schema["$schema"],
        "$ref": "#/$defs/ActionRequest",
        "$defs": registry.bundle_schema["$defs"],
    }
    registry._validate(schema, action_request)

    invalid_requests = []
    missing_unit = copy.deepcopy(action_request)
    del missing_unit["operation"]["parameters"]["position_unit"]
    invalid_requests.append(missing_unit)

    wrong_unit = copy.deepcopy(action_request)
    wrong_unit["operation"]["parameters"]["position_unit"] = "degree"
    invalid_requests.append(wrong_unit)

    wrong_rotation_unit = copy.deepcopy(action_request)
    wrong_rotation_unit["operation"]["parameters"]["rotation_unit"] = "unity_unit"
    invalid_requests.append(wrong_rotation_unit)

    unknown_action = copy.deepcopy(action_request)
    unknown_action["operation"]["action"] = "unity.transform.set_unknown"
    invalid_requests.append(unknown_action)

    for request in invalid_requests:
        try:
            registry._validate(schema, request)
        except ValueError:
            continue
        raise AssertionError("invalid action semantics must be rejected")
