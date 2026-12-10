from __future__ import annotations

import pytest

from teaching_platform.core.action_gate import (
    ACTION_COMPONENT,
    ACTION_CREATE,
    ACTION_DELETE,
    ACTION_MATERIAL,
    ACTION_RENAME,
    ACTION_REPARENT,
    ACTION_SCENE_REOPEN,
    ACTION_SCENE_SAVE,
    ACTION_TRANSFORM,
    ALLOWED_LOCAL_ACTIONS,
    ActionGate,
    LocalActionGrant,
)
from teaching_platform.core.errors import PlatformError

PROJECT = "D:/project/unity-p2-action"


def _grant(**overrides) -> LocalActionGrant:
    values = {
        "project_root": PROJECT,
        "action": ACTION_TRANSFORM,
        "target_name": "P2Target",
    }
    values.update(overrides)
    return LocalActionGrant.single(**values)


def test_local_action_grant_is_bound_to_project_target_and_one_write():
    grant = _grant()
    gate = ActionGate()

    gate.authorize_local_action(
        grant,
        project_root="d:\\PROJECT\\unity-p2-action",
        target_name="P2Target",
        action=ACTION_TRANSFORM,
    )

    assert grant.remaining_uses == 0
    with pytest.raises(PlatformError) as exhausted:
        gate.authorize_local_action(
            grant,
            project_root=PROJECT,
            target_name="P2Target",
            action=ACTION_TRANSFORM,
        )
    assert exhausted.value.code == "AUTH_REQUIRED"


@pytest.mark.parametrize(
    ("project_root", "target_name", "action", "reason"),
    [
        ("D:/other", "P2Target", ACTION_TRANSFORM, "另一个工程"),
        (PROJECT, "Other", ACTION_TRANSFORM, "另一个对象"),
        (PROJECT, "P2Target", ACTION_RENAME, "未覆盖该动作"),
    ],
)
def test_local_action_grant_rejects_scope_mismatch(project_root, target_name, action, reason):
    grant = _grant()

    with pytest.raises(PlatformError) as error:
        ActionGate().authorize_local_action(
            grant,
            project_root=project_root,
            target_name=target_name,
            action=action,
        )

    assert reason
    assert error.value.code == "SCOPE_DENIED"
    assert grant.remaining_uses == 1


def test_whitelist_covers_the_contract_actions_and_nothing_else():
    assert set(ALLOWED_LOCAL_ACTIONS) == {
        ACTION_CREATE,
        ACTION_RENAME,
        ACTION_TRANSFORM,
        ACTION_COMPONENT,
        ACTION_SCENE_SAVE,
        ACTION_SCENE_REOPEN,
        ACTION_DELETE,
        ACTION_REPARENT,
        ACTION_MATERIAL,
    }
    # 状态动作都绑定具体对象：不能凭"某个工程"就整棵层级地去删、去挂、去换材质。
    assert ALLOWED_LOCAL_ACTIONS[ACTION_DELETE] is True
    assert ALLOWED_LOCAL_ACTIONS[ACTION_REPARENT] is True
    assert ALLOWED_LOCAL_ACTIONS[ACTION_MATERIAL] is True


def test_unknown_action_is_rejected_before_any_software_call():
    grant = _grant(action="unity.scene.export")

    with pytest.raises(PlatformError) as error:
        ActionGate().authorize_local_action(
            grant,
            project_root=PROJECT,
            target_name="P2Target",
            action="unity.scene.export",
        )

    assert error.value.code == "SCOPE_DENIED"
    assert error.value.details[0]["code"] == "LOCAL_ACTION_OUT_OF_SCOPE"
    assert grant.remaining_uses == 1


def test_create_grant_needs_no_target_and_consumes_once():
    grant = LocalActionGrant.single(project_root=PROJECT, action=ACTION_CREATE)

    ActionGate().authorize_local_action(
        grant,
        project_root=PROJECT,
        action=ACTION_CREATE,
    )

    assert grant.remaining_uses == 0


def test_targeted_action_without_target_is_rejected():
    grant = _grant(target_name=None)

    with pytest.raises(PlatformError) as error:
        ActionGate().authorize_local_action(
            grant,
            project_root=PROJECT,
            action=ACTION_TRANSFORM,
        )

    assert error.value.code == "SCOPE_DENIED"
    assert grant.remaining_uses == 1


def test_scene_action_requires_the_matching_saved_scene():
    grant = LocalActionGrant.single(
        project_root=PROJECT,
        action=ACTION_SCENE_SAVE,
        scene_path="Assets/Scenes/SampleScene.unity",
    )

    with pytest.raises(PlatformError):
        ActionGate().authorize_local_action(
            grant,
            project_root=PROJECT,
            action=ACTION_SCENE_SAVE,
            scene_path="Assets/Scenes/Other.unity",
        )
    assert grant.remaining_uses == 1

    ActionGate().authorize_local_action(
        grant,
        project_root=PROJECT,
        action=ACTION_SCENE_SAVE,
        scene_path="assets\\scenes\\samplescene.unity",
    )
    assert grant.remaining_uses == 0


def test_scene_action_without_scene_path_is_rejected():
    grant = LocalActionGrant.single(project_root=PROJECT, action=ACTION_SCENE_REOPEN)

    with pytest.raises(PlatformError) as error:
        ActionGate().authorize_local_action(
            grant,
            project_root=PROJECT,
            action=ACTION_SCENE_REOPEN,
        )

    assert error.value.code == "SCOPE_DENIED"


def test_component_action_is_bound_to_its_target():
    grant = _grant(action=ACTION_COMPONENT, target_name="P2Target")

    ActionGate().authorize_local_action(
        grant,
        project_root=PROJECT,
        action=ACTION_COMPONENT,
        target_name="P2Target",
    )
    assert grant.remaining_uses == 0
