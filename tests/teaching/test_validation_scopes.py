from __future__ import annotations

from teaching_platform.teaching.validation import ValidationScope, ValidationState, ValidationStatus


def test_recipe_preview_and_attempt_validation_states_remain_independent():
    recipe = ValidationStatus(scope=ValidationScope.RECIPE, state=ValidationState.PASS, revision=1)
    preview = ValidationStatus(scope=ValidationScope.TASK_PREVIEW, state=ValidationState.PASS, revision=1)
    attempt = ValidationStatus(scope=ValidationScope.FORMAL_ATTEMPT, state=ValidationState.NOT_EVALUATED, revision=1)

    assert recipe.passed and preview.passed
    assert not attempt.passed
