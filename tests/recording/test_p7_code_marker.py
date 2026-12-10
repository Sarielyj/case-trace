import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
ANALYZER = ROOT / "scripts" / "analyze_p7_code_marker.py"


def load_analyzer():
    spec = importlib.util.spec_from_file_location("p7_code_marker", ANALYZER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_legacy_10_bit_profile_uses_historical_bit_and_state_pixels():
    analyzer = load_analyzer()

    profile = analyzer.marker_profile("legacy-10bit")

    assert profile["bit_centers_x"] == tuple(20 + 10 * bit for bit in range(10))
    assert profile["state_sample_x"] == 120
    assert profile["roi_x"] == 128


def test_current_12_bit_profile_remains_the_default():
    analyzer = load_analyzer()

    assert analyzer.marker_profile("current-12bit") == {
        "bit_centers_x": tuple(20 + 10 * bit for bit in range(12)),
        "state_sample_x": 142,
        "roi_x": 790,
    }


def test_marker_render_delay_is_reported_separately_from_clock_mapping(tmp_path, monkeypatch):
    analyzer = load_analyzer()
    events = []
    for code in range(1, 7):
        rendered_qpc_ns = code * 500_000_000
        events.append(
            {
                "code": code,
                "state": "magenta" if code % 2 else "green",
                "requested_qpc_ns": rendered_qpc_ns - (300_000_000 if code == 3 else 1_000_000),
                "rendered_qpc_ns": rendered_qpc_ns,
            }
        )
    events_path = tmp_path / "events.jsonl"
    events_path.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")

    codes = [code for code in range(1, 7) for _ in range(15)]
    states = ["magenta" if code % 2 else "green" for code in codes]
    pts_ms = [frame * 33.0 for frame in range(len(codes))]
    monkeypatch.setattr(analyzer.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(analyzer, "rgb_states", lambda *args: (codes, states, pts_ms))

    report = analyzer.analyze(tmp_path / "video.mkv", events_path, 100, "current-12bit")

    assert report["marker_update_width_max_ms"] == 300.0
    assert report["uncertainty_ms"] <= 100
    assert report["status"] == "passed"


@pytest.mark.parametrize(
    ("replacement_offset_ms", "continuity_key"),
    [(0, "zero_interval_count"), (-1, "negative_interval_count")],
)
def test_non_increasing_pts_blocks_clock_mapping_pass(tmp_path, monkeypatch, replacement_offset_ms, continuity_key):
    analyzer = load_analyzer()
    events = [
        {
            "code": code,
            "state": "magenta" if code % 2 else "green",
            "rendered_qpc_ns": code * 500_000_000,
        }
        for code in range(1, 7)
    ]
    events_path = tmp_path / "events.jsonl"
    events_path.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")

    codes = [code for code in range(1, 7) for _ in range(15)]
    states = ["magenta" if code % 2 else "green" for code in codes]
    pts_ms = [frame * 33.0 for frame in range(len(codes))]
    pts_ms[30] = pts_ms[29] + replacement_offset_ms
    monkeypatch.setattr(analyzer.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(analyzer, "rgb_states", lambda *args: (codes, states, pts_ms))

    report = analyzer.analyze(tmp_path / "video.mkv", events_path, 100, "current-12bit")

    assert report["status"] == "invalid_pts"
    assert report["pts_continuity"][continuity_key] == 1
    assert report["judgment"]["clock_to_pts"] == "needs_review"
