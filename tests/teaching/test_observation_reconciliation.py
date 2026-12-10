from __future__ import annotations

from teaching_platform.teaching.observation import Observation, reconcile_observations


def test_data_change_without_ui_change_keeps_visibility_unverified():
    result = reconcile_observations(
        data=[Observation("data", 1, 10, 10, 1), Observation("data", 2, 20, 20, 2)],
        ui=[Observation("ui", "idle", 10, 10, 1), Observation("ui", "idle", 20, 20, 2)],
    )

    assert result.data_changed is True
    assert result.ui_changed is False
    assert "ui_observation_missing" in result.gaps


def test_ui_change_without_data_change_is_not_a_verified_write():
    result = reconcile_observations(
        data=[Observation("data", 1, 10, 10, 1), Observation("data", 1, 20, 20, 2)],
        ui=[Observation("ui", "idle", 10, 10, 1), Observation("ui", "selected", 20, 20, 2)],
    )

    assert result.ui_changed is True
    assert result.data_changed is False
    assert "state_confirmation_missing" in result.gaps


def test_reverted_state_is_not_reported_as_net_change():
    result = reconcile_observations(
        data=[
            Observation("data", 1, 10, 10, 1),
            Observation("data", 2, 15, 15, 2),
            Observation("data", 1, 20, 20, 3),
        ],
        ui=[],
    )

    assert result.data_changed is False
    assert result.intermediate_change_observed is True


def test_delayed_event_keeps_source_time_and_flags_ingest_delay():
    result = reconcile_observations(
        data=[Observation("data", 1, 10, 10, 1), Observation("data", 2, 20, 20, 2)],
        ui=[],
        event_received_at_ms=100,
        event_captured_at_ms=20,
        max_event_delay_ms=30,
    )

    assert result.event_delay_ms == 80
    assert "event_delayed" in result.gaps
