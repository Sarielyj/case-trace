from __future__ import annotations

import pytest

from teaching_platform.teaching.unity_target import validate_project_root


def test_unity_recipe_target_rejects_a_different_project_before_gui_run(tmp_path):
    expected = tmp_path / "isolated"
    actual = tmp_path / "source"

    with pytest.raises(ValueError, match="Unity 实例工程根目录不匹配"):
        validate_project_root(str(actual), str(expected))


def test_unity_recipe_target_accepts_same_project_root_with_slash_variation(tmp_path):
    expected = tmp_path / "isolated"
    actual = str(expected).replace("\\", "/")

    validate_project_root(actual, str(expected))
