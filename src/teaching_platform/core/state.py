from __future__ import annotations

from .models import AttemptState, JobState


_JOB_TRANSITIONS = {
    JobState.QUEUED: {JobState.RUNNING, JobState.STOP_REQUESTED, JobState.FAILED, JobState.CANCELLED},
    JobState.RUNNING: {
        JobState.STOP_REQUESTED,
        JobState.PAUSED,
        JobState.NEEDS_AGENT,
        JobState.RECONCILING,
        JobState.COMPLETED,
        JobState.FAILED,
        JobState.CANCELLED,
    },
    JobState.STOP_REQUESTED: {
        JobState.PAUSED,
        JobState.RECONCILING,
        JobState.COMPLETED,
        JobState.FAILED,
        JobState.CANCELLED,
    },
    JobState.PAUSED: {JobState.QUEUED, JobState.RUNNING, JobState.STOP_REQUESTED, JobState.CANCELLED},
    JobState.NEEDS_AGENT: {JobState.QUEUED, JobState.PAUSED, JobState.CANCELLED, JobState.FAILED},
    JobState.RECONCILING: {JobState.PAUSED, JobState.NEEDS_AGENT, JobState.COMPLETED, JobState.FAILED},
    JobState.COMPLETED: set(),
    JobState.FAILED: set(),
    JobState.CANCELLED: set(),
}

_ATTEMPT_TRANSITIONS = {
    AttemptState.PREPARED: {AttemptState.DISPATCHED, AttemptState.CANCELLED, AttemptState.FAILED},
    AttemptState.DISPATCHED: {
        AttemptState.RUNNING,
        AttemptState.SUCCEEDED,
        AttemptState.FAILED,
        AttemptState.CANCELLED,
        AttemptState.UNKNOWN,
    },
    AttemptState.RUNNING: {
        AttemptState.SUCCEEDED,
        AttemptState.FAILED,
        AttemptState.CANCELLED,
        AttemptState.UNKNOWN,
    },
    AttemptState.UNKNOWN: {AttemptState.SUCCEEDED, AttemptState.FAILED},
    AttemptState.SUCCEEDED: set(),
    AttemptState.FAILED: set(),
    AttemptState.CANCELLED: set(),
}


class InvalidTransition(ValueError):
    pass


def transition_job(current: JobState | str, target: JobState | str) -> JobState:
    source, destination = JobState(current), JobState(target)
    if destination not in _JOB_TRANSITIONS[source]:
        raise InvalidTransition(f"作业状态不允许从 {source.value} 转到 {destination.value}")
    return destination


def transition_attempt(current: AttemptState | str, target: AttemptState | str) -> AttemptState:
    source, destination = AttemptState(current), AttemptState(target)
    if destination not in _ATTEMPT_TRANSITIONS[source]:
        raise InvalidTransition(f"动作尝试状态不允许从 {source.value} 转到 {destination.value}")
    return destination
