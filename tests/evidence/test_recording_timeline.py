from teaching_platform.evidence.timeline import build_timeline


def test_recording_review_gate_overrides_earlier_recipe_success_in_timeline():
    records = [(1, "run", "runner_report", {"status": "passed"}),
               (2, "run", "recording_report", {"status": "passed", "teaching_status": "needs_review", "teaching_publishable": False})]
    timeline = build_timeline(records, run_id="run")
    assert timeline["report"]["status"] == "needs_review"
    assert timeline["report"]["recipe_status"] == "passed"
    assert timeline["report"]["teaching_publishable"] is False


def test_recording_failure_is_not_hidden_by_prior_recipe_pass():
    records = [(1, "run", "runner_report", {"status": "passed"}),
               (2, "run", "recording_failure", {"error": "disk_low", "teaching_publishable": False})]
    assert build_timeline(records, run_id="run")["report"]["status"] == "failed"
