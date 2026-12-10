from __future__ import annotations

from teaching_platform.recording.base import RecordingState, RecordingSession
import pytest


def test_starting_waits_for_first_frame_and_finalize_requires_stop():
    session = RecordingSession("new")
    session.starting()
    assert session.state is RecordingState.STARTING
    assert not session.capture_valid
    session.first_frame()
    assert session.state is RecordingState.RECORDING
    with pytest.raises(ValueError):
        session.finalized(artifact_id="x", frame_count=1, duration_ms=10)


def test_abort_is_idempotent_and_keeps_first_reason():
    session = RecordingSession("new")
    session.aborted("first")
    session.aborted("second")
    assert session.error == "first"


def test_recording_is_not_publishable_before_finalized_media():
    session = RecordingSession("rec-001")
    session.started()
    session.first_frame()

    assert session.publishable is False

    session.stopping()
    session.finalized(artifact_id="artifact-001", frame_count=1, duration_ms=100)

    assert session.publishable is True
    assert session.state is RecordingState.FINALIZED


def test_failed_recording_cannot_be_marked_finalized():
    session = RecordingSession("rec-002")
    session.started()
    session.failed("disk_full")

    try:
        session.finalized(artifact_id="artifact-002", frame_count=10, duration_ms=1000)
    except ValueError:
        pass
    else:
        raise AssertionError("failed capture must not be published")


def test_aborted_recording_is_terminal_and_never_publishable():
    session = RecordingSession("rec-003")
    session.started()
    session.first_frame()

    session.aborted("capture_process_exited")

    assert session.state is RecordingState.ABORTED
    assert session.error == "capture_process_exited"
    assert session.capture_valid is False
    assert session.publishable is False

    try:
        session.finalized(artifact_id="artifact-003", frame_count=1, duration_ms=100)
    except ValueError:
        pass
    else:
        raise AssertionError("aborted capture must not be finalized")


def test_recording_can_only_stop_after_start():
    session = RecordingSession("rec-004")

    try:
        session.stopping()
    except ValueError:
        pass
    else:
        raise AssertionError("prepared capture cannot enter stopping")

    session.started()
    session.stopping()
    assert session.state is RecordingState.STOPPING
