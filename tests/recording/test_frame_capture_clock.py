import time

from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.teaching.frame_evidence import FrameWindow


def test_capture_interval_measures_call_instead_of_late_database_write(tmp_path):
    store = EvidenceStore(tmp_path / "e.db")
    called = []
    def capture(*_):
        called.append(time.monotonic_ns())
        return "frame.png"
    window = FrameWindow(store, action_id="run-step", step_id="step", capture=capture)
    window.shot("submit", "after")
    row = store.list_action("run-step")[0]
    payload = row["payload"]
    assert payload["capture_started_monotonic_ns"] <= called[0] <= payload["capture_finished_monotonic_ns"]
    assert payload["capture_finished_monotonic_ns"] <= row["created_at_monotonic_ns"]
    assert payload["clock_id"] == store.clock_id
