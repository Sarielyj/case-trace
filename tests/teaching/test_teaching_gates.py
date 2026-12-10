from __future__ import annotations

from teaching_platform.teaching.validation import TeachingAssessment, assess_teaching


def test_can_make_without_teaching_method_is_rejected():
    result = assess_teaching(TeachingAssessment(can_make=True, method_observed=False, visible_actions={"result"}))

    assert result.passed is False
    assert "required_method_not_observed" in result.issues


def test_correct_result_without_required_visible_steps_is_rejected():
    result = assess_teaching(
        TeachingAssessment(
            can_make=True,
            method_observed=True,
            visible_actions={"entry", "result"},
            required_visible_actions={"entry", "target", "interaction", "commit", "result"},
        )
    )

    assert result.passed is False
    assert "visibility_evidence_missing" in result.issues
