from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any


class FrameworkStore:
    """单进程 SQLite 状态与追加式事件存储。"""

    def __init__(self, database_path: str | Path) -> None:
        path = str(database_path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                revision INTEGER NOT NULL,
                control_revision INTEGER NOT NULL,
                plan_revision INTEGER NOT NULL,
                phase TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id),
                job_state TEXT NOT NULL,
                stage_state TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                task_id TEXT NOT NULL,
                job_id TEXT,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS event_recovery_floor (
                task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
                earliest_sequence INTEGER NOT NULL CHECK (earliest_sequence > 0)
            );
            CREATE TABLE IF NOT EXISTS source_events (
                stream_id TEXT NOT NULL,
                source_id TEXT NOT NULL,
                generation INTEGER NOT NULL,
                source_sequence INTEGER NOT NULL,
                event_sequence INTEGER NOT NULL UNIQUE REFERENCES events(sequence),
                dedupe_json TEXT NOT NULL,
                PRIMARY KEY(stream_id, source_id, generation, source_sequence)
            );
            CREATE TABLE IF NOT EXISTS idempotency (
                scope TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                job_id TEXT,
                response_json TEXT,
                PRIMARY KEY (scope, idempotency_key)
            );
            PRAGMA user_version = 1;
            """
        )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def canonical_json(value: Any) -> str:
        return FrameworkStore._json(value)

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return json.loads(row["payload_json"]) if row else None

    def create_task(self, task: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO tasks(task_id, revision, control_revision, plan_revision, phase, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    task["task_id"], task["revision"], task["control_revision"], task["plan_revision"],
                    task["phase"], self._json(task),
                ),
            )

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._decode(self._db.execute("SELECT payload_json FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    def save_task(self, task: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE tasks SET revision=?, control_revision=?, plan_revision=?, phase=?, payload_json=? WHERE task_id=?",
                (
                    task["revision"], task["control_revision"], task["plan_revision"], task["phase"],
                    self._json(task), task["task_id"],
                ),
            )

    def create_job(self, job: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO jobs(job_id, task_id, job_state, stage_state, payload_json) VALUES (?, ?, ?, ?, ?)",
                (job["job_id"], job["task_id"], job["job_state"], job["stage_state"], self._json(job)),
            )

    def save_job(self, job: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE jobs SET job_state=?, stage_state=?, payload_json=? WHERE job_id=?",
                (job["job_state"], job["stage_state"], self._json(job), job["job_id"]),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._decode(self._db.execute("SELECT payload_json FROM jobs WHERE job_id=?", (job_id,)).fetchone())

    def get_job_for_task(self, task_id: str, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT payload_json FROM jobs WHERE task_id=? AND job_id=?", (task_id, job_id)
            ).fetchone()
            return self._decode(row)

    def list_jobs_for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT payload_json FROM jobs WHERE task_id=? ORDER BY rowid DESC", (task_id,)
            ).fetchall()
            return [json.loads(row["payload_json"]) for row in rows]

    def append_event(self, task_id: str, event_type: str, payload: dict[str, Any], job_id: str | None = None) -> str:
        event_id = "evt_" + uuid.uuid4().hex
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO events(event_id, task_id, job_id, event_type, payload_json) VALUES (?, ?, ?, ?, ?)",
                (event_id, task_id, job_id, event_type, self._json(payload)),
            )
            return str(cursor.lastrowid)

    def persist_queued_job(
        self,
        job: dict[str, Any],
        intent_payload: dict[str, Any],
        idempotency_scope: str,
        idempotency_key: str,
        response: dict[str, Any],
        *,
        event_type: str = "execution_intent_persisted",
        completed_payload_hash: str | None = None,
    ) -> str:
        event_id = "evt_" + uuid.uuid4().hex
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "INSERT INTO events(event_id, task_id, job_id, event_type, payload_json) VALUES (?, ?, ?, ?, ?)",
                    (event_id, job["task_id"], job["job_id"], event_type, self._json(intent_payload)),
                )
                event_cursor = str(cursor.lastrowid)
                job["event_cursor"] = event_cursor
                self._db.execute(
                    "INSERT INTO jobs(job_id, task_id, job_state, stage_state, payload_json) VALUES (?, ?, ?, ?, ?)",
                    (job["job_id"], job["task_id"], job["job_state"], job["stage_state"], self._json(job)),
                )
                if completed_payload_hash is None:
                    updated = self._db.execute(
                        "UPDATE idempotency SET state='complete', job_id=?, response_json=? "
                        "WHERE scope=? AND idempotency_key=? AND state='reserved'",
                        (job["job_id"], self._json(response), idempotency_scope, idempotency_key),
                    ).rowcount
                    if updated != 1:
                        raise RuntimeError("执行作业的幂等预留记录已不存在或状态已改变。")
                else:
                    self._db.execute(
                        "INSERT INTO idempotency(scope, idempotency_key, payload_hash, state, job_id, response_json) "
                        "VALUES (?, ?, ?, 'complete', ?, ?)",
                        (idempotency_scope, idempotency_key, completed_payload_hash, job["job_id"], self._json(response)),
                    )
                self._db.execute("COMMIT")
                return event_cursor
            except Exception:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def cancel_queued_job(
        self,
        job: dict[str, Any],
        idempotency_scope: str,
        idempotency_key: str,
        response: dict[str, Any],
    ) -> str:
        """原子记录未派发取消、作业终态和对应的幂等响应。"""
        event_id = "evt_" + uuid.uuid4().hex
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "INSERT INTO events(event_id, task_id, job_id, event_type, payload_json) VALUES (?, ?, ?, ?, ?)",
                    (
                        event_id,
                        job["task_id"],
                        job["job_id"],
                        "segment_cancelled",
                        self._json({
                            "job_id": job["job_id"],
                            "attempt_state": "cancelled",
                            "side_effect_state": "absent",
                        }),
                    ),
                )
                event_cursor = str(cursor.lastrowid)
                job["event_cursor"] = event_cursor
                updated_job = self._db.execute(
                    "UPDATE jobs SET job_state=?, stage_state=?, payload_json=? WHERE job_id=? AND job_state='queued'",
                    (job["job_state"], job["stage_state"], self._json(job), job["job_id"]),
                ).rowcount
                updated_idempotency = self._db.execute(
                    "UPDATE idempotency SET state='complete', response_json=? "
                    "WHERE scope=? AND idempotency_key=? AND job_id=? AND state='complete'",
                    (self._json(response), idempotency_scope, idempotency_key, job["job_id"]),
                ).rowcount
                if updated_job != 1 or updated_idempotency != 1:
                    raise RuntimeError("排队作业或其幂等记录已不存在或状态已改变。")
                self._db.execute("COMMIT")
                return event_cursor
            except Exception:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def read_events(
        self, task_id: str, after_sequence: int = 0, limit: int = 50, earliest_sequence: int = 1,
        *, job_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT sequence, event_id, task_id, job_id, event_type, payload_json, created_at "
                "FROM events WHERE task_id=? AND sequence>? AND sequence>=? "
                "AND (? IS NULL OR job_id=?) ORDER BY sequence LIMIT ?",
                (task_id, after_sequence, earliest_sequence, job_id, job_id, limit),
            ).fetchall()
            return [
                {
                    "sequence": row["sequence"],
                    "event_id": row["event_id"],
                    "task_id": row["task_id"],
                    "job_id": row["job_id"],
                    "event_type": row["event_type"],
                    "payload": json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    def event_recovery_floor(self, task_id: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT earliest_sequence FROM event_recovery_floor WHERE task_id=?", (task_id,)
            ).fetchone()
            return row["earliest_sequence"] if row else 1

    def set_event_recovery_floor(self, task_id: str, earliest_sequence: int) -> None:
        """设置该任务的最早可读事件序号；保留 SQLite 历史行和来源去重记录。"""
        with self._lock:
            task = self._db.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise KeyError(task_id)
            previous = self.event_recovery_floor(task_id)
            latest = self.latest_event_sequence(task_id)
            if earliest_sequence < previous or earliest_sequence > latest + 1:
                raise ValueError("事件恢复基线只能单调前移，且不能超过最新事件之后一位。")
            self._db.execute(
                "INSERT INTO event_recovery_floor(task_id, earliest_sequence) VALUES (?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET earliest_sequence=excluded.earliest_sequence",
                (task_id, earliest_sequence),
            )

    def list_completed_adapter_observations(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT e.sequence, e.task_id, e.payload_json FROM events e "
                "JOIN jobs j ON j.job_id=e.job_id "
                "WHERE e.event_type='adapter_observation' AND j.job_state='completed' "
                "ORDER BY e.sequence"
            ).fetchall()
            return [
                {
                    "sequence": row["sequence"],
                    "task_id": row["task_id"],
                    "payload": json.loads(row["payload_json"]),
                }
                for row in rows
            ]

    def append_source_event(self, task_id: str, event: dict[str, Any]) -> tuple[int, bool]:
        dedupe_fields = {key: value for key, value in event.items() if key != "received_at_ms"}
        dedupe_json = self._json(dedupe_fields)
        identity = (event["stream_id"], event["source_id"], event["generation"], event["source_sequence"])
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                existing = self._db.execute(
                    "SELECT event_sequence, dedupe_json FROM source_events "
                    "WHERE stream_id=? AND source_id=? AND generation=? AND source_sequence=?",
                    identity,
                ).fetchone()
                if existing is not None:
                    if existing["dedupe_json"] != dedupe_json:
                        raise ValueError("同一来源序号已存在不同事件内容。")
                    self._db.execute("COMMIT")
                    return existing["event_sequence"], True

                payload = {
                    "source_event_type": event["event_type"],
                    "stream_id": event["stream_id"],
                    "source_id": event["source_id"],
                    "generation": event["generation"],
                    "source_sequence": event["source_sequence"],
                    "received_at_ms": event["received_at_ms"],
                    "captured_at_ms": event["captured_at_ms"],
                    "payload_schema": event["payload_schema"],
                    "correlation_id": event["correlation_id"],
                    "event_kind": event["event_kind"],
                    "payload": event["payload"],
                }
                event_id = "evt_" + uuid.uuid4().hex
                cursor = self._db.execute(
                    "INSERT INTO events(event_id, task_id, event_type, payload_json) VALUES (?, ?, ?, ?)",
                    (event_id, task_id, "source_event", self._json(payload)),
                )
                sequence = cursor.lastrowid
                self._db.execute(
                    "INSERT INTO source_events(stream_id, source_id, generation, source_sequence, event_sequence, dedupe_json) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (*identity, sequence, dedupe_json),
                )
                self._db.execute("COMMIT")
                return sequence, False
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def source_event_gaps(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            groups = self._db.execute(
                "SELECT DISTINCT s.stream_id, s.source_id, s.generation FROM source_events s "
                "JOIN events e ON e.sequence=s.event_sequence WHERE e.task_id=?",
                (task_id,),
            ).fetchall()
            gaps = []
            for group in groups:
                rows = self._db.execute(
                    "SELECT s.source_sequence FROM source_events s JOIN events e ON e.sequence=s.event_sequence "
                    "WHERE e.task_id=? AND s.stream_id=? AND s.source_id=? AND s.generation=? "
                    "ORDER BY s.source_sequence",
                    (task_id, group["stream_id"], group["source_id"], group["generation"]),
                ).fetchall()
                missing = []
                previous = 0
                for row in rows:
                    current = row["source_sequence"]
                    if current > previous + 1:
                        missing.append([previous + 1, current - 1])
                    previous = current
                if missing:
                    gaps.append({
                        "stream_id": group["stream_id"],
                        "source_id": group["source_id"],
                        "generation": group["generation"],
                        "missing_ranges": missing,
                    })
            return gaps

    def latest_event_sequence(self, task_id: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT MAX(sequence) AS sequence FROM events WHERE task_id=?", (task_id,)).fetchone()
            return row["sequence"] or 0

    def reserve_idempotency(self, scope: str, key: str, payload_hash: str) -> dict[str, Any] | None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT payload_hash, state, job_id, response_json FROM idempotency WHERE scope=? AND idempotency_key=?",
                    (scope, key),
                ).fetchone()
                if row is None:
                    self._db.execute(
                        "INSERT INTO idempotency(scope, idempotency_key, payload_hash, state) VALUES (?, ?, ?, 'reserved')",
                        (scope, key, payload_hash),
                    )
                    self._db.execute("COMMIT")
                    return None
                self._db.execute("COMMIT")
                return {
                    "payload_hash": row["payload_hash"],
                    "state": row["state"],
                    "job_id": row["job_id"],
                    "response": json.loads(row["response_json"]) if row["response_json"] else None,
                }
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def get_idempotency(self, scope: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT payload_hash, state, job_id, response_json FROM idempotency WHERE scope=? AND idempotency_key=?",
                (scope, key),
            ).fetchone()
            if row is None:
                return None
            return {
                "payload_hash": row["payload_hash"],
                "state": row["state"],
                "job_id": row["job_id"],
                "response": json.loads(row["response_json"]) if row["response_json"] else None,
            }

    def complete_idempotency(self, scope: str, key: str, response: dict[str, Any], job_id: str | None = None) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE idempotency SET state='complete', job_id=?, response_json=? WHERE scope=? AND idempotency_key=?",
                (job_id, self._json(response), scope, key),
            )

    def mark_idempotency_unknown(self, scope: str, key: str, job_id: str | None = None) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE idempotency SET state='unknown', job_id=? WHERE scope=? AND idempotency_key=?",
                (job_id, scope, key),
            )

    def recover_interrupted_work(self) -> None:
        with self._lock:
            rows = self._db.execute(
                "SELECT job_id, task_id, payload_json FROM jobs WHERE job_state IN ('queued', 'running', 'stop_requested')"
            ).fetchall()
            for row in rows:
                job = json.loads(row["payload_json"])
                job.update(
                    job_state="reconciling",
                    stage_state="blocked",
                    attempt_state="unknown",
                    next_action="reconcile",
                )
                job["blocked_reason"] = "process_restarted_with_unconfirmed_attempt"
                self.save_job(job)
                self._db.execute(
                    "UPDATE idempotency SET state='unknown', response_json=NULL "
                    "WHERE job_id=? AND scope LIKE 'run_segment:%' AND state='complete'",
                    (row["job_id"],),
                )
                self.append_event(
                    row["task_id"], "recovery_required", {"job_id": row["job_id"], "attempt_state": "unknown"}, row["job_id"]
                )
            self._db.execute("UPDATE idempotency SET state='unknown' WHERE state='reserved'")
