from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "settle_unity_editor.py"
_SPEC = importlib.util.spec_from_file_location("settle_unity_editor", _SCRIPT_PATH)
_MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC is not None and _SPEC.loader is not None
_SPEC.loader.exec_module(_MODULE)
settle_summary = _MODULE.settle_summary
select_settle_candidate = _MODULE.select_settle_candidate


def test_settle_summary_marks_dirty_or_compiling_editor_as_unsettled():
    settled = settle_summary(
        {
            "data": {
                "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
                "assets": {"is_updating": False, "external_changes_dirty": False},
                "observed_at_unix_ms": 1,
            }
        }
    )
    assert settled["settled"] is True
    assert settled["problems"] == []

    dirty = settle_summary(
        {
            "data": {
                "compilation": {"is_compiling": False, "is_domain_reload_pending": False},
                "assets": {"is_updating": False, "external_changes_dirty": True},
            }
        }
    )
    assert dirty["settled"] is False
    assert dirty["problems"] == ["external_changes_dirty"]

    compiling = settle_summary(
        {
            "compilation": {"is_compiling": True, "is_domain_reload_pending": True},
            "assets": {"is_updating": False, "external_changes_dirty": False},
        }
    )
    assert compiling["problems"] == ["is_compiling", "is_domain_reload_pending"]


def test_settle_candidate_is_the_isolated_p2_copy(project_root):
    candidate = select_settle_candidate(project_root)

    assert candidate.candidate_id == "unity.p2.isolated"
    assert candidate.configuration["expected_instance_name"] == "unity-p2-action"
    assert candidate.configuration["expected_project_root"].replace("\\", "/").endswith(
        "samples/unity-p2-action"
    )


def test_settle_tool_never_requests_write_capability():
    assert "transform_write" not in _MODULE.SETTLE_CAPABILITIES
    assert _MODULE.SETTLE_CAPABILITIES == {"scene_read", "read"}
