from __future__ import annotations

from pathlib import Path

from teaching_platform.evidence.checkpoints import (
    CHECKPOINT_MILESTONE,
    CHECKPOINT_PRE_ACTION,
    COPY_INITIAL,
    COPY_ORIGINAL,
    COPY_RECOVERY,
    COPY_WORKING,
    capture_checkpoint,
    checkpoint_from_payload,
    checkpoint_payload,
    diff_checkpoints,
    manifest_diff,
    project_copy_plan,
    restore_actions,
    snapshot_objects,
    tree_manifest,
    verify_restore,
)


def _state(*objects, scene="Assets/Scenes/SampleScene.unity", dirty=False):
    return {
        "objects": [dict(item) for item in objects],
        "active_scene": scene,
        "is_dirty": dirty,
    }


def _cube(name="Cube", position=(0, 0, 0), components=("Transform",), primitive="cube"):
    return {
        "name": name,
        "global_id": f"gid:{name}",
        "position": list(position),
        "components": list(components),
        "primitive": primitive,
    }


def test_snapshot_normalises_both_payload_shapes_and_sorts_names():
    objects = snapshot_objects(
        {
            "objects": [
                {"name": "Zeta", "position": [0, 0, 1], "components": ["Transform"]},
                {"name": "Alpha", "position": [1, 0, 0], "components": ["Transform", "BoxCollider"]},
            ]
        }
    )
    assert [item["name"] for item in objects] == ["Alpha", "Zeta"]
    assert objects[0]["components"] == ("BoxCollider", "Transform")

    from_others = snapshot_objects(
        {"target_name": "P2Target", "position": [0, 0, 0], "others": {"P2Sentinel": [5, 0, 0]}}
    )
    assert [item["name"] for item in from_others] == ["P2Sentinel", "P2Target"]


def test_checkpoint_round_trips_and_digest_is_stable():
    state = _state(_cube(), _cube("Sentinel", (5, 0, 0)))
    first = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE, state=state, evidence_sequence=12, created_at_ms=1000
    )
    payload = checkpoint_payload(first)
    second = checkpoint_from_payload(payload)

    assert second.digest == first.digest
    assert second.objects == first.objects
    assert first.checkpoint_id.startswith("cp-milestone-1000-")

    same = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE, state=state, evidence_sequence=12, created_at_ms=2000
    )
    assert same.digest == first.digest


def test_diff_reports_added_removed_and_changed():
    before = capture_checkpoint(
        kind=CHECKPOINT_PRE_ACTION,
        state=_state(_cube(), _cube("Old", (1, 0, 0))),
        evidence_sequence=1,
    )
    after = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state(_cube(position=(1, 2, 3)), _cube("New", (2, 0, 0))),
        evidence_sequence=2,
    )

    diff = diff_checkpoints(before, after)

    assert diff["added"] == ["New"]
    assert diff["removed"] == ["Old"]
    assert [item["field"] for item in diff["changed"]] == ["position"]
    assert diff["identical"] is False


def test_verify_restore_matches_when_state_returns_to_the_checkpoint():
    checkpoint = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state(_cube(position=(1, 2, 3))),
        evidence_sequence=7,
    )

    restored = verify_restore(checkpoint, _state(_cube(position=(1, 2, 3))))
    assert restored["matches"] is True
    assert restored["gaps"] == []

    drifted = verify_restore(checkpoint, _state(_cube(position=(0, 0, 0))))
    assert drifted["matches"] is False
    assert "position_mismatch:Cube" in drifted["gaps"]


def test_restore_actions_express_removal_with_a_whitelist_action():
    checkpoint = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state(
            _cube(position=(1, 2, 3), components=("Transform", "Rigidbody")),
            _cube("Marker", (3, 0, 0)),
        ),
        evidence_sequence=4,
    )
    current = _state(_cube(position=(0, 0, 0)), _cube("Extra", (9, 0, 0)))

    plan = restore_actions(checkpoint, current)
    actions = {(item["action"], item["target_name"]) for item in plan["actions"]}

    assert ("unity.transform.set", "Cube") in actions
    assert ("unity.component.add", "Cube") in actions
    assert ("unity.object.create_primitive", "Marker") in actions
    # 删除现在是白名单动作，不再是缺口：多余的 Extra 可以被明确删掉。
    assert ("unity.object.delete", "Extra") in actions
    assert not any(gap.startswith("extra_object:") for gap in plan["gaps"])
    assert plan["expressible"] is True


def test_restore_actions_carry_rotation_scale_parent_and_material():
    checkpoint = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state(
            {
                "name": "Cube",
                "primitive": "cube",
                "position": [0, 0, 0],
                "rotation_euler": [0, 45, 0],
                "scale": [1.5, 1, 0.5],
                "parent": "Root",
                "material": "Blue",
                "components": ["Transform"],
            }
        ),
        evidence_sequence=1,
    )
    current = _state(_cube(position=(0, 0, 0)))

    plan = restore_actions(checkpoint, current)
    transform = [item for item in plan["actions"] if item["action"] == "unity.transform.set"]
    actions = {(item["action"], item["target_name"]) for item in plan["actions"]}

    assert len(transform) == 1, plan["actions"]
    assert transform[0]["parameters"]["rotation_euler"] == [0.0, 45.0, 0.0]
    assert transform[0]["parameters"]["scale"] == [1.5, 1.0, 0.5]
    assert "position" not in transform[0]["parameters"]
    assert ("unity.hierarchy.reparent", "Cube") in actions
    assert ("unity.material.set", "Cube") in actions


def test_restore_actions_report_unknown_state_fields_as_gaps():
    checkpoint = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state(_cube(position=(1, 2, 3))),
        evidence_sequence=1,
    )
    missing_rotation = _state(
        {
            "name": "Cube",
            "primitive": "cube",
            "position": [1, 2, 3],
            "rotation_euler": [0, 45, 0],
            "components": ["Transform"],
        }
    )

    plan = restore_actions(checkpoint, missing_rotation)

    assert plan["actions"] == []
    assert "rotation_euler_unknown:Cube" in plan["gaps"]
    assert plan["expressible"] is False


def test_diff_detects_rotation_and_scale_changes():
    before = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state(
            {
                "name": "Cube",
                "primitive": "cube",
                "position": [0, 0, 0],
                "rotation_euler": [0, 0, 0],
                "scale": [1, 1, 1],
            }
        ),
        evidence_sequence=1,
    )
    after = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state(
            {
                "name": "Cube",
                "primitive": "cube",
                "position": [0, 0, 0],
                "rotation_euler": [0, 45, 0],
                "scale": [2, 1, 1],
            }
        ),
        evidence_sequence=2,
    )

    diff = diff_checkpoints(before, after)
    fields = {item["field"] for item in diff["changed"]}

    assert diff["identical"] is False
    assert fields == {"rotation_euler", "scale"}
    assert f"rotation_euler_mismatch:Cube" in verify_restore(before, _state_cube_after(after))["gaps"]


def _state_cube_after(checkpoint):
    """把检查点对象还原成状态载荷，给 verify_restore 用。"""

    item = dict(checkpoint.objects[0])
    item["components"] = list(item["components"])
    return {"objects": [item], "active_scene": checkpoint.scene_path}


def test_restore_actions_flags_unknown_primitives_instead_of_guessing():
    checkpoint = capture_checkpoint(
        kind=CHECKPOINT_MILESTONE,
        state=_state({"name": "Mystery", "position": [0, 0, 0], "components": ["Transform"]}),
        evidence_sequence=1,
    )

    plan = restore_actions(checkpoint, _state())

    assert plan["actions"] == []
    assert plan["gaps"] == ["missing_object:Mystery:primitive_unknown"]


def test_tree_manifest_detects_writes_and_skips_generated_directories(tmp_path: Path):
    root = tmp_path / "project"
    (root / "Assets" / "Scenes").mkdir(parents=True)
    (root / "Assets" / "Scenes" / "SampleScene.unity").write_text("v1", encoding="utf-8")
    (root / "Library").mkdir()
    (root / "Library" / "noise.json").write_text("ignored", encoding="utf-8")

    before = tree_manifest(root)
    assert list(before) == ["Assets/Scenes/SampleScene.unity"]

    (root / "Assets" / "Scenes" / "SampleScene.unity").write_text("v2", encoding="utf-8")
    after = tree_manifest(root)
    diff = manifest_diff(before, after)

    assert diff["changed"] == ["Assets/Scenes/SampleScene.unity"]
    assert diff["identical"] is False

    same = manifest_diff(after, tree_manifest(root))
    assert same["identical"] is True


def test_project_copy_plan_keeps_the_original_read_only(tmp_path: Path):
    plan = project_copy_plan(
        original_root=tmp_path / "orig", copies_root=tmp_path / "copies"
    )

    assert sorted(plan["roots"]) == sorted(
        [COPY_ORIGINAL, COPY_INITIAL, COPY_WORKING, COPY_RECOVERY]
    )
    assert plan["writable"] == sorted([COPY_INITIAL, COPY_WORKING, COPY_RECOVERY])
    assert COPY_ORIGINAL not in plan["writable"]
    assert "initial/working/recovery" in plan["original_untouched_rule"]
