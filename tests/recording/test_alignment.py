import pytest

from teaching_platform.recording import alignment


def anchor(low=1000, high=1020):
    return {"first_frame_low_ns": low * 1_000_000, "first_frame_high_ns": high * 1_000_000, "clock_id": "clock"}


def event(low=1060, high=1070, clock="clock"):
    return {"sequence": 7, "kind": "capture", "start_ns": low * 1_000_000, "end_ns": high * 1_000_000, "clock_id": clock}


def test_maps_to_actual_next_pts_across_dropped_frames():
    result = alignment.map_events([event()], anchor(), [0, 40, 120])
    mapped = result["events"][0]
    assert mapped["pts_ms"] == 120
    assert mapped["uncertainty_ms"] == 80
    assert result["status"] == "passed"


@pytest.mark.parametrize("ev,anc,pts,reason", [
    (event(clock="other"), anchor(), [0, 100], "clock_mismatch"),
    (event(900, 910), anchor(), [0, 100], "outside_media"),
    (event(1600, 1610), anchor(), [0, 100], "outside_media"),
    (event(1300, 1300), anchor(1000, 1500), [0, 40, 120], "uncertainty_exceeded"),
    ({"sequence": 7}, anchor(), [0, 100], "event_time_missing"),
])
def test_uncertain_or_missing_events_never_pass(ev, anc, pts, reason):
    result = alignment.map_events([ev], anc, pts)
    assert result["status"] == "needs_review"
    assert reason in result["events"][0]["reasons"]


@pytest.mark.parametrize("pts", [[], [0, 40, 30], [0, 40, 40], [float("nan")], [0, float("inf")]])
def test_invalid_pts_rejected(pts):
    with pytest.raises(ValueError):
        alignment.map_events([event()], anchor(), pts)


def test_empty_events_are_not_success_and_nonzero_first_pts_is_supported():
    assert alignment.map_events([], anchor(), [0, 40])["status"] == "needs_review"
    assert alignment.map_events([event()], anchor(), [500, 540, 620])["events"][0]["pts_ms"] == 620
