from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class ValidationScope(StrEnum):
    RECIPE = "recipe"
    TASK_PREVIEW = "task_preview"
    FORMAL_ATTEMPT = "formal_attempt"


class ValidationState(StrEnum):
    NOT_EVALUATED = "not_evaluated"
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True)
class ValidationStatus:
    scope: ValidationScope
    state: ValidationState
    revision: int

    @property
    def passed(self) -> bool:
        return self.state is ValidationState.PASS


@dataclass(frozen=True)
class TeachingAssessment:
    can_make: bool
    method_observed: bool
    visible_actions: set[str] = field(default_factory=set)
    required_visible_actions: set[str] = field(default_factory=set)
    state_evidence_present: bool = True


@dataclass(frozen=True)
class TeachingAssessmentResult:
    passed: bool
    issues: tuple[str, ...]


def assess_teaching(assessment: TeachingAssessment) -> TeachingAssessmentResult:
    issues: list[str] = []
    if not assessment.can_make:
        issues.append("production_capability_missing")
    if not assessment.method_observed:
        issues.append("required_method_not_observed")
    if not assessment.required_visible_actions.issubset(assessment.visible_actions):
        issues.append("visibility_evidence_missing")
    if not assessment.state_evidence_present:
        issues.append("state_evidence_missing")
    return TeachingAssessmentResult(passed=not issues, issues=tuple(issues))
