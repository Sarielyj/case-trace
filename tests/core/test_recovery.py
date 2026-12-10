from __future__ import annotations

import pytest

from teaching_platform.core.action_gate import (
    ACTION_COMPONENT,
    ACTION_CREATE,
    ACTION_RENAME,
    ACTION_SCENE_SAVE,
    ACTION_TRANSFORM,
)
from teaching_platform.core.recovery import (
    APPLIED,
    INSPECT,
    NOT_APPLIED,
    NO_RETRY,
    RETRY_SAFE,
    RETRY_WITH_LOOKUP,
    UNKNOWN,
    analyse_change_log,
    build_intent,
    observation_objects,
    reconcile_action,
    recovery_steps,
)


def _state(objects, *, target=None, position=None):
    payload = {"objects": [dict(name=name, **rest) for name, rest in objects.items()]}
    if target:
        payload["target_name"] = target
        payload["position"] = position
    return payload


def test_state_normalisation_accepts_objects_and_p2_others():
    objects = observation_objects(
        {
            "objects": [
                {"name": "Cube", "position": [1, 2, 3], "components": ["Transform", "BoxCollider"]},
            ]
        }
    )
    assert objects["Cube"]["position"] == [1.0, 2.0, 3.0]
    assert objects["Cube"]["components"] == ("Transform", "BoxCollider")

    others = observation_objects(
        {"target_name": "P2Target", "position": [0, 0, 0], "others": {"P2Sentinel": [5, 0, 0]}}
    )
    assert set(others) == {"P2Target", "P2Sentinel"}
    assert others["P2Sentinel"]["position"] == [5.0, 0.0, 0.0]


def test_transform_is_applied_only_when_state_confirms_it():
    intent = build_intent(
        ACTION_TRANSFORM, target_name="Cube", parameters={"position": [1, 2, 3]}, action_id="a1"
    )
    before = _state({"Cube": {"position": [0, 0, 0]}})
    after = _state({"Cube": {"position": [1, 2, 3]}})

    report = reconcile_action(
        intent=intent,
        before_state=before,
        after_state=after,
        changes=[{"sequence": 1, "kind": "transformed", "object_name": "Cube", "action_id": "a1"}],
        receipt={"success": True},
    )

    assert report["verdict"] == APPLIED
    assert report["basis"] == "receipt+state"
    assert report["decision"] == NO_RETRY
    assert recovery_steps(report) == []


def test_applied_by_state_is_flagged_when_the_receipt_was_lost():
    intent = build_intent(
        ACTION_TRANSFORM, target_name="Cube", parameters={"position": [1, 2, 3]}, action_id="a1"
    )
    report = reconcile_action(
        intent=intent,
        before_state=_state({"Cube": {"position": [0, 0, 0]}}),
        after_state=_state({"Cube": {"position": [1, 2, 3]}}),
        changes=[{"sequence": 7, "kind": "transformed", "object_name": "Cube", "action_id": "a1"}],
        receipt=None,
    )

    assert report["verdict"] == APPLIED
    assert report["basis"] == "state"
    assert "reconciled_without_receipt" in report["gaps"]
    assert "receipt_missing" in report["gaps"]


def test_unchanged_state_after_lost_receipt_is_not_applied_and_safe_to_retry():
    intent = build_intent(
        ACTION_TRANSFORM, target_name="Cube", parameters={"position": [1, 2, 3]}, action_id="a1"
    )
    report = reconcile_action(
        intent=intent,
        before_state=_state({"Cube": {"position": [0, 0, 0]}}),
        after_state=_state({"Cube": {"position": [0, 0, 0]}}),
        changes=[],
        receipt=None,
    )

    assert report["verdict"] == NOT_APPLIED
    assert report["decision"] == RETRY_SAFE
    assert recovery_steps(report)[0]["step"] == "retry"


def test_create_with_unknown_provenance_is_never_counted_as_success():
    intent = build_intent(
        ACTION_CREATE, target_name="Marker", parameters={"name": "Marker", "primitive": "cube"}, action_id="a2"
    )
    before = _state({"P2Target": {"position": [0, 0, 0]}})
    after = _state({"P2Target": {"position": [0, 0, 0]}, "Marker": {"position": [2, 0, 0]}})

    report = reconcile_action(
        intent=intent,
        before_state=before,
        after_state=after,
        changes=[{"sequence": 3, "kind": "component_added", "object_name": "Marker", "action_id": "a2"}],
        receipt=None,
    )

    assert report["verdict"] == UNKNOWN
    assert report["decision"] == INSPECT
    assert "creation_provenance_unknown" in report["gaps"]
    assert recovery_steps(report)[0]["step"] == "inspect"


def test_create_is_applied_when_the_object_was_absent_and_a_creation_event_exists():
    intent = build_intent(
        ACTION_CREATE, target_name="Marker", parameters={"name": "Marker", "primitive": "cube"}, action_id="a2"
    )
    report = reconcile_action(
        intent=intent,
        before_state=_state({"P2Target": {"position": [0, 0, 0]}}),
        after_state=_state(
            {"P2Target": {"position": [0, 0, 0]}, "Marker": {"position": [0, 0, 0]}}
        ),
        changes=[{"sequence": 4, "kind": "created", "object_name": "Marker", "action_id": "a2"}],
        receipt={"success": True},
    )

    assert report["verdict"] == APPLIED
    assert "creation_provenance_unknown" not in report["gaps"]


def test_create_retry_always_looks_up_first():
    intent = build_intent(
        ACTION_CREATE, target_name="Marker", parameters={"name": "Marker", "primitive": "cube"}, action_id="a2"
    )
    report = reconcile_action(
        intent=intent,
        before_state=_state({"P2Target": {"position": [0, 0, 0]}}),
        after_state=_state({"P2Target": {"position": [0, 0, 0]}}),
        changes=[],
        receipt={"success": False, "error": "TARGET_MISSING"},
    )

    assert report["verdict"] == NOT_APPLIED
    assert report["decision"] == RETRY_WITH_LOOKUP
    steps = recovery_steps(report)
    assert steps[0]["step"] == "retry"
    assert steps[0]["lookup_first"] is True


def test_rename_is_applied_when_the_new_name_exists_and_the_old_one_is_gone():
    intent = build_intent(ACTION_RENAME, target_name="Cube", parameters={"name": "Board"}, action_id="a3")
    report = reconcile_action(
        intent=intent,
        before_state=_state({"Cube": {"position": [0, 0, 0]}}),
        after_state=_state({"Board": {"position": [0, 0, 0]}}),
        changes=[{"sequence": 9, "kind": "renamed", "object_name": "Board", "action_id": "a3"}],
        receipt={"success": True},
    )
    assert report["verdict"] == APPLIED


def test_component_add_requires_the_component_in_the_readback():
    intent = build_intent(
        ACTION_COMPONENT,
        target_name="Cube",
        parameters={"component_type": "Rigidbody"},
        action_id="a4",
    )
    applied = reconcile_action(
        intent=intent,
        before_state=_state({"Cube": {"position": [0, 0, 0], "components": ["Transform"]}}),
        after_state=_state(
            {"Cube": {"position": [0, 0, 0], "components": ["Transform", "Rigidbody"]}}
        ),
        receipt={"success": True},
    )
    assert applied["verdict"] == APPLIED

    retried = reconcile_action(
        intent=intent,
        before_state=_state({"Cube": {"position": [0, 0, 0], "components": ["Transform"]}}),
        after_state=_state({"Cube": {"position": [0, 0, 0], "components": ["Transform"]}}),
        receipt={"success": True},
    )
    assert retried["verdict"] == NOT_APPLIED


def test_scene_save_is_judged_by_the_dirty_flag():
    intent = build_intent(ACTION_SCENE_SAVE, parameters={"is_dirty": False}, action_id="a5")

    saved = reconcile_action(
        intent=intent,
        before_state={"is_dirty": True},
        after_state={"is_dirty": False},
        receipt={"success": True},
    )
    assert saved["verdict"] == APPLIED

    still_dirty = reconcile_action(
        intent=intent,
        before_state={"is_dirty": True},
        after_state={"is_dirty": True},
    )
    assert still_dirty["verdict"] == NOT_APPLIED


def test_missing_event_and_attribution_are_reported_as_gaps():
    intent = build_intent(
        ACTION_TRANSFORM, target_name="Cube", parameters={"position": [1, 2, 3]}, action_id="a1"
    )
    report = reconcile_action(
        intent=intent,
        before_state=_state({"Cube": {"position": [0, 0, 0]}}),
        after_state=_state({"Cube": {"position": [1, 2, 3]}}),
        changes=[{"sequence": 2, "kind": "transformed", "object_name": "Cube", "action_id": None}],
        receipt={"success": True},
        change_log_gaps=["collector_restarted"],
    )

    assert "change_event_missing" in report["gaps"]
    assert "change_unattributed" in report["gaps"]
    assert "collector_restarted" in report["gaps"]


def test_late_event_is_flagged():
    intent = build_intent(
        ACTION_TRANSFORM, target_name="Cube", parameters={"position": [1, 2, 3]}, action_id="a1"
    )
    report = reconcile_action(
        intent=intent,
        before_state=_state({"Cube": {"position": [0, 0, 0]}}),
        after_state=_state({"Cube": {"position": [1, 2, 3]}}),
        changes=[
            {
                "sequence": 5,
                "kind": "transformed",
                "object_name": "Cube",
                "action_id": "a1",
                "at_unix_ms": 5000,
            }
        ],
        receipt={"success": True},
        observed_at_ms=4000,
    )
    assert "change_event_late" in report["gaps"]


@pytest.mark.parametrize(
    ("records", "since", "expected"),
    [
        ([{"sequence": 3}, {"sequence": 4}], 1, ["sequence_gap:1->3"]),
        ([{"sequence": 1}, {"sequence": 1}], None, None),
    ],
)
def test_change_log_detects_sequence_gaps(records, since, expected):
    report = analyse_change_log(records, since_sequence=since)
    if expected is None:
        assert report["out_of_order"] == [1]
    else:
        assert expected[0] in report["gaps"]
        assert report["complete"] is False


def test_change_log_detects_duplicates_and_unattributed_events():
    report = analyse_change_log(
        [
            {"sequence": 1, "kind": "transformed", "object_name": "Cube", "action_id": "a1"},
            {"sequence": 2, "kind": "transformed", "object_name": "Cube", "action_id": "a1"},
            {"sequence": 3, "kind": "renamed", "object_name": "Cube", "action_id": None},
        ],
        expected_action_id="a1",
    )

    assert report["duplicates"] == [2]
    assert report["unattributed"] == [3]


def test_change_log_is_complete_when_sequences_are_contiguous():
    report = analyse_change_log(
        [
            {"sequence": 5, "kind": "created", "object_name": "A", "action_id": "a1"},
            {"sequence": 6, "kind": "transformed", "object_name": "A", "action_id": "a1"},
        ],
        since_sequence=4,
        expected_action_id="a1",
    )
    assert report["complete"] is True
    assert report["first_sequence"] == 5
    assert report["last_sequence"] == 6


def test_transform_reconciles_with_scalar_parameters():
    before = _state({"Cube": {"position": [0.0, 0.0, 0.0], "global_id": "g1"}})
    after = _state({"Cube": {"position": [1.0, 2.0, 3.0], "global_id": "g1"}})
    intent = build_intent(ACTION_TRANSFORM, target_name="Cube", parameters={"x": 1.0, "y": 2.0, "z": 3.0}, action_id="a1")

    report = reconcile_action(intent=intent, before_state=before, after_state=after, receipt={"success": True})

    assert report["verdict"] == APPLIED
    assert report["expected"]["position"] == [1.0, 2.0, 3.0]


def test_create_with_preexisting_name_is_not_counted_as_applied():
    before = _state({"Cube": {"position": [0.0, 0.0, 0.0], "global_id": "g1"}})
    after = _state({"Cube": {"position": [0.0, 0.0, 0.0], "global_id": "g1"}})
    intent = build_intent(ACTION_CREATE, parameters={"primitive": "cube", "name": "Cube"}, action_id="a1")

    report = reconcile_action(intent=intent, before_state=before, after_state=after, receipt={"success": True})

    assert report["verdict"] == NOT_APPLIED
    assert report["decision"] == RETRY_WITH_LOOKUP


def test_duplicate_records_do_not_double_count_matching_events():
    changes = [
        {"sequence": 1, "kind": "transformed", "object_name": "Cube", "action_id": "a1"},
        {"sequence": 2, "kind": "transformed", "object_name": "Cube", "action_id": "a1", "duplicate_of": 1},
    ]
    report = analyse_change_log(changes, expected_action_id="a1")

    assert report["record_count"] == 1
    assert report["duplicates"] == []
    assert report["complete"] is True


def test_rename_events_are_matched_by_new_name():
    before = _state({"Cube": {"position": [0.0, 0.0, 0.0], "global_id": "g1"}})
    after = _state({"Ball": {"position": [0.0, 0.0, 0.0], "global_id": "g1"}})
    intent = build_intent(ACTION_RENAME, target_name="Cube", parameters={"name": "Ball"}, action_id="a1")
    changes = [{"sequence": 1, "kind": "renamed", "object_name": "Ball", "previous_value": "Cube", "action_id": "a1"}]

    report = reconcile_action(
        intent=intent, before_state=before, after_state=after, changes=changes, receipt={"success": True}
    )

    assert report["matching_change_sequences"] == [1]
    assert report["gaps"] == []
