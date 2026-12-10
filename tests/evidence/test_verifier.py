from __future__ import annotations

import hashlib

import pytest

from teaching_platform.evidence.verifier import describe_screenshot, verify_transform_action


def _screenshot(name: str, digest: str) -> dict:
    return {
        "ref": f"Assets/Screenshots/{name}",
        "path": f"/project/Assets/Screenshots/{name}",
        "exists": True,
        "size": 2048,
        "sha256": digest * 64,
    }


@pytest.fixture
def valid_case():
    request = {
        "target_name": "P2Target",
        "expected_before": [0.0, 0.0, 0.0],
        "requested_position": [1.0, 2.0, 3.0],
    }
    before = {
        "target_name": "P2Target",
        "position": [0.0, 0.0, 0.0],
        "target_screen_point": [320.0, 240.0, 12.0],
        "others": {"P2Sentinel": [5.0, 0.0, 0.0]},
        "inspector_open": False,
    }
    result = {"success": True, "event_received": True, "position": [1.0, 2.0, 3.0]}
    after = {
        "target_name": "P2Target",
        "position": [1.0, 2.0, 3.0],
        "target_screen_point": [370.0, 340.0, 12.0],
        "others": {"P2Sentinel": [5.0, 0.0, 0.0]},
        "inspector_open": False,
    }
    screenshots = {"before": _screenshot("p2-before.png", "a"), "after": _screenshot("p2-after.png", "b")}
    return request, before, result, after, screenshots


def test_transform_verifier_accepts_matching_real_state_and_screenshot_refs(valid_case):
    request, before, result, after, screenshots = valid_case

    verdict = verify_transform_action(request, before, result, after, screenshots)

    assert verdict["passed"] is True
    assert {check["name"] for check in verdict["checks"]} >= {
        "before_matches_request",
        "result_matches_readback",
        "readback_matches_screen_point",
        "unrelated_objects_unchanged",
        "changed_while_inspector_closed",
        "screenshots_referenced",
        "screenshot_files_verified",
        "screenshots_distinct",
    }


@pytest.mark.parametrize(
    ("mutate", "expected_check"),
    [
        (lambda c: c[3].update(position=[0.0, 0.0, 0.0]), "event_without_value_change"),
        (lambda c: c[3]["others"].update(P2Sentinel=[9.0, 0.0, 0.0]), "unrelated_objects_unchanged"),
        (lambda c: c[4].update(after=""), "screenshots_referenced"),
        (lambda c: c[3].update(inspector_open=True), "changed_while_inspector_closed"),
        (
            lambda c: c[3].update(target_screen_point=[320.0, 240.0, 12.0]),
            "readback_matches_screen_point",
        ),
        (lambda c: c[4]["before"].update(exists=False), "screenshot_files_verified"),
        (lambda c: c[4]["after"].update(sha256="a" * 64), "screenshots_distinct"),
    ],
)
def test_transform_verifier_exposes_failed_evidence_conditions(valid_case, mutate, expected_check):
    case = list(valid_case)
    mutate(case)

    verdict = verify_transform_action(*case)

    assert verdict["passed"] is False
    failed = {check["name"] for check in verdict["checks"] if not check["passed"]}
    assert expected_check in failed


def test_transform_verifier_requires_screen_point_evidence(valid_case):
    request, before, result, after, screenshots = valid_case
    before.pop("target_screen_point")

    verdict = verify_transform_action(request, before, result, after, screenshots)

    failed = {check["name"] for check in verdict["checks"] if not check["passed"]}
    assert "readback_matches_screen_point" in failed


def test_describe_screenshot_records_real_file_metadata(tmp_path):
    target = tmp_path / "Assets" / "Screenshots" / "p2-before.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"\x89PNG\r\n\x1a\npayload")

    metadata = describe_screenshot(tmp_path, "Assets/Screenshots/p2-before.png")

    assert metadata["exists"] is True
    assert metadata["size"] == target.stat().st_size
    assert metadata["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert metadata["path"] == str(target)


def test_describe_screenshot_flags_missing_file(tmp_path):
    metadata = describe_screenshot(tmp_path, "Assets/Screenshots/p2-missing.png")

    assert metadata["exists"] is False
    assert metadata["size"] == 0
    assert metadata["sha256"] == ""
