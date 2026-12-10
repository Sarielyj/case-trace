import sqlite3

from teaching_platform.evidence.store import EvidenceStore


def test_old_database_preserves_unknown_precision_and_migration_is_idempotent(tmp_path):
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE action_evidence (sequence INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT NOT NULL, stage TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    db.execute("INSERT INTO action_evidence(action_id, stage, payload_json) VALUES ('run', 'runner_report', '{}')")
    db.commit()
    db.close()
    for _ in range(2):
        store = EvidenceStore(path)
        row = store.list_action("run")[0]
        assert row.get("created_at_ms", "missing") is None
        assert row.get("created_at_monotonic_ns", "missing") is None
        assert row.get("clock_id", "missing") is None
        store.close()


def test_new_evidence_has_clock_domain_and_recording_root(tmp_path):
    store = EvidenceStore(tmp_path / "new.sqlite3")
    store.append("run", "recording_started", {})
    store.append("run-step", "subaction_timing", {})
    rows = store.list_run("run")
    assert len(rows) == 2
    assert all(row["created_at_ms"] > 0 for row in rows)
    assert rows[1]["created_at_monotonic_ns"] >= rows[0]["created_at_monotonic_ns"]
    assert all(row["clock_id"] == store.clock_id for row in rows)
    store.close()
