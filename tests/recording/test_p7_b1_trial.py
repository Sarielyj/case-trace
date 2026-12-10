from __future__ import annotations

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "artifacts" / "p7-matrix-v3" / "run_b1_trial.py"


def load_runner():
    spec = importlib.util.spec_from_file_location("p7_b1_trial", RUNNER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_b1_capture_preserves_ddagrab_pts_with_millisecond_encoder_timebase(tmp_path):
    runner = load_runner()

    args = runner.build_ffmpeg_args(tmp_path / "progress.txt", tmp_path / "recording.mkv")

    index = args.index("-enc_time_base")
    assert args[index + 1] == "1:1000"


def test_b1_trial_exit_code_fails_when_any_required_gate_fails():
    runner = load_runner()
    manifest = {
        "status": "completed_all_cycles",
        "completed_cycles": 4,
        "skipped_cycles": 0,
        "cycles": [{"status": "passed"} for _ in range(4)],
    }

    assert runner.trial_exit_code(manifest, ffmpeg_exit=0, sampler_exit=0) == 0
    assert runner.trial_exit_code(manifest, ffmpeg_exit=1, sampler_exit=0) != 0
    assert runner.trial_exit_code(manifest, ffmpeg_exit=0, sampler_exit=1) != 0

    incomplete = {**manifest, "status": "failed_or_incomplete_cycles", "completed_cycles": 3}
    assert runner.trial_exit_code(incomplete, ffmpeg_exit=0, sampler_exit=0) != 0
