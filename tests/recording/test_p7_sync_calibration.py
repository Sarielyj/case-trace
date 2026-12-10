import importlib.util
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ANALYZER = ROOT / "scripts" / "analyze_p7_sync_calibration.py"


def load_analyzer():
    spec = importlib.util.spec_from_file_location("p7_sync_calibration", ANALYZER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_marker_reader_maps_current_qpc_fields_to_global_monotonic_ns(tmp_path):
    analyzer = load_analyzer()
    events = tmp_path / "marker.events.jsonl"
    events.write_text(json.dumps({
        "index": 1,
        "state": "green",
        "requested_monotonic_ns": 2_000_000_000,
        "rendered_monotonic_ns": 2_001_000_000,
        "requested_qpc_ns": 107_704_183_600_300,
        "rendered_qpc_ns": 107_704_185_126_100,
    }) + "\n", encoding="utf-8")

    rows = analyzer._read_marker_events(events)

    assert rows[0]["update_started_monotonic_ns"] == 107_704_183_600_300
    assert rows[0]["update_finished_monotonic_ns"] == 107_704_185_126_100


def test_marker_reader_keeps_legacy_monotonic_fields(tmp_path):
    analyzer = load_analyzer()
    events = tmp_path / "legacy-marker.events.jsonl"
    events.write_text(json.dumps({
        "index": 1,
        "state": "magenta",
        "update_started_monotonic_ns": 123_000,
        "update_finished_monotonic_ns": 456_000,
    }) + "\n", encoding="utf-8")

    rows = analyzer._read_marker_events(events)

    assert rows[0]["update_started_monotonic_ns"] == 123_000
    assert rows[0]["update_finished_monotonic_ns"] == 456_000


def test_encoded_marker_events_are_not_matched_by_two_state_color_only():
    analyzer = load_analyzer()
    events = [{
        "index": 1,
        "state": "green",
        "code": 42,
        "update_started_monotonic_ns": 1_000_000,
        "update_finished_monotonic_ns": 2_000_000,
    }]
    transitions = [{"pts_before_ms": 10.0, "pts_after_ms": 20.0, "state": "green"}]

    assert analyzer._match_edges(events, transitions) == []
