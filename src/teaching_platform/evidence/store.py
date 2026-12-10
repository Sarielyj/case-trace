from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from uuid import uuid4
from pathlib import Path
from typing import Any

_CLOCK_ID = uuid4().hex

# 只有"运行级"阶段会写在运行根上；步骤记录永远挂在 `run_id-step_id` 上。
RUN_ROOT_STAGES = frozenset(
    {
        "preflight",
        "template_loaded",
        "initial_state",
        "change_log_baseline",
        "runner_report",
        "runner_failure",
        "project_copies",
        "scene_before",
        "checkpoint_pre_action",
        "checkpoint_milestone",
        "copy_project_manifest",
        "original_project_manifest",
        "restore_plan",
        "restore_verification",
        "gap_probe",
        "out_of_band_edit",
        "out_of_band_changes",
        "out_of_band_analysis",
        "template_report",
        "retry_lookup",
        "recording_started",
        "recording_report",
        "recording_failure",
    }
)


# 证据阶段名的白名单：写错一个字母就会静默落库，之后时间线读不到又查不出原因。
STAGE_NAMES = frozenset(
    {
        "acceptance_failed",
        "budget_stop",
        "change_log_baseline",
        "change_log_gaps",
        "after",
        "before",
        "changes",
        "copy_manifest_unavailable",
        "receipt_dropped",
        "idempotent_retry",
        "collector_epoch_changed",
        "checkpoint_milestone",
        "checkpoint_pre_action",
        "connection_rebound",
        "copy_project_manifest",
        "frame",
        "gap_probe",
        "initial_state",
        "key_event",
        "object_preparation",
        "observation_started",
        "observation_stopped",
        "original_project_manifest",
        "out_of_band_analysis",
        "out_of_band_changes",
        "out_of_band_edit",
        "post_state",
        "pre_state",
        "preflight",
        "prepared_state",
        "project_copies",
        "reconciliation",
        "rejection_tests",
        "request",
        "result",
        "result_dispatch_failed",
        "restore_plan",
        "restore_verification",
        "retry_lookup",
        "run_meta",
        "runner_failure",
        "runner_report",
        "scene_before",
        "scene_restored",
        "screenshot_after",
        "screenshot_before",
        "screenshot_files",
        "screenshot_refs",
        "state_after",
        "step_request",
        "step_diff",
        "step_result",
        "step_summary",
        "template_loaded",
        "template_report",
        "verification",
        "visibility_proof",
        "recording_started",
        "recording_report",
        "recording_failure",
        "subaction_timing",
    }
)
# 逐步可见性证据按 ``visibility:<item>`` 命名，项目数在配方里声明的六项之内。
STAGE_PREFIXES = ("check_failed:", "rejection_", "visibility:")
# 六项可见性证据按 visibility:<item> 命名；项名形状在这里收窄，避免任意字符串落库。
_VISIBILITY_ITEM_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")


def validate_stage(stage: str) -> str:
    """校验阶段名；不认识的名字直接报错，避免拼错后静默落库。"""

    name = str(stage)
    if name in STAGE_NAMES:
        return name
    if name.startswith("visibility:"):
        item = name.split(":", 1)[1]
        # 只判前缀会让 `visibility:foo` 之类未登记的项名混进证据库。
        if _VISIBILITY_ITEM_PATTERN.fullmatch(item):
            return name
    elif any(name.startswith(prefix) and len(name) > len(prefix) for prefix in STAGE_PREFIXES):
        return name
    raise ValueError(f"未登记的证据阶段名：{name}（先加进 STAGE_NAMES 再写入）")


def run_root_of(action_id: str, roots: set[str]) -> str:
    """把 action_id 归到运行根：取最长匹配前缀，避免 `a` 与 `a-b` 同时为根时错挂。"""

    if action_id in roots:
        return action_id
    candidates = [root for root in roots if action_id.startswith(f"{root}-")]
    if candidates:
        return max(candidates, key=len)
    return action_id


class EvidenceStore:
    """追加保存单次动作的请求、观测、回执和验证结论。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.clock_id = _CLOCK_ID
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # API 处理器在线程池里读时间线，连接不能绑死在创建线程上。
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS action_evidence (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                action_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # 旧行的精度未知，新增列保持 NULL，不能从秒级文本伪造毫秒。
        columns = {row[1] for row in self._connection.execute("PRAGMA table_info(action_evidence)")}
        for name, kind in (("created_at_ms", "INTEGER"), ("created_at_monotonic_ns", "INTEGER"), ("clock_id", "TEXT")):
            if name not in columns:
                self._connection.execute(f"ALTER TABLE action_evidence ADD COLUMN {name} {kind}")
        self._connection.commit()

    def append(self, action_id: str, stage: str, payload: dict[str, Any]) -> int:
        if not action_id or not stage:
            raise ValueError("action_id 和 stage 不能为空。")
        stage = validate_stage(stage)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self._lock:
            cursor = self._connection.execute(
                "INSERT INTO action_evidence (action_id, stage, payload_json, created_at_ms, created_at_monotonic_ns, clock_id) VALUES (?, ?, ?, ?, ?, ?)",
                (action_id, stage, encoded, time.time_ns() // 1_000_000, time.monotonic_ns(), self.clock_id),
            )
            self._connection.commit()
            return int(cursor.lastrowid)

    def owner_of(self, sequence: int) -> str | None:
        """这条证据属于哪个 action_id；不存在则返回 None。"""

        with self._lock:
            row = self._connection.execute(
                "SELECT action_id FROM action_evidence WHERE sequence = ?",
                (int(sequence),),
            ).fetchone()
        return None if row is None else str(row["action_id"])

    def list_action(self, action_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT sequence, stage, payload_json, created_at, created_at_ms, created_at_monotonic_ns, clock_id FROM action_evidence "
                "WHERE action_id = ? ORDER BY sequence",
                (action_id,),
            ).fetchall()
        return [
            {
                "sequence": row["sequence"],
                "stage": row["stage"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
                "created_at_ms": row["created_at_ms"],
                "created_at_monotonic_ns": row["created_at_monotonic_ns"],
                "clock_id": row["clock_id"],
            }
            for row in rows
        ]

    def list_run(self, run_id: str) -> list[dict[str, Any]]:
        """取一次运行的全部证据（运行根 + 其下步骤），顺序即写入顺序。"""

        with self._lock:
            roots = self._roots()
            members = sorted(
                {item for item in self._action_ids() if run_root_of(item, roots) == run_id}
            )
            if not members:
                return []
            placeholders = ",".join("?" for _ in members)
            rows = self._connection.execute(
                f"SELECT sequence, action_id, stage, payload_json, created_at, created_at_ms, created_at_monotonic_ns, clock_id FROM action_evidence "
                f"WHERE action_id IN ({placeholders}) ORDER BY sequence",
                tuple(members),
            ).fetchall()
        return [
            {
                "sequence": row["sequence"],
                "action_id": row["action_id"],
                "stage": row["stage"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
                "created_at_ms": row["created_at_ms"],
                "created_at_monotonic_ns": row["created_at_monotonic_ns"],
                "clock_id": row["clock_id"],
            }
            for row in rows
        ]

    def runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """列出证据库里的运行：运行根自身与以其为前缀的步骤记录合并为一次运行。"""

        with self._lock:
            rows = self._connection.execute(
                "SELECT action_id, MIN(sequence) AS first_sequence, "
                "MAX(sequence) AS last_sequence, COUNT(*) AS entries "
                "FROM action_evidence GROUP BY action_id ORDER BY MIN(sequence)"
            ).fetchall()
            roots = self._roots()
        buckets: dict[str, dict[str, Any]] = {}
        for row in rows:
            action_id = str(row["action_id"])
            root = run_root_of(action_id, roots)
            bucket = buckets.setdefault(
                root,
                {
                    "run_id": root,
                    "first_sequence": int(row["first_sequence"]),
                    "last_sequence": int(row["last_sequence"]),
                    "entries": 0,
                    "actions": 0,
                },
            )
            bucket["entries"] += int(row["entries"])
            bucket["actions"] += 1
            bucket["first_sequence"] = min(bucket["first_sequence"], int(row["first_sequence"]))
            bucket["last_sequence"] = max(bucket["last_sequence"], int(row["last_sequence"]))
        # 只有"写在运行根阶段上"的 action_id 才算一次运行；孤儿步骤记录不冒充运行。
        listed = [bucket for bucket in buckets.values() if bucket["run_id"] in roots]
        ordered = sorted(listed, key=lambda item: item["first_sequence"], reverse=True)
        return ordered[:limit]

    def orphan_action_ids(self) -> list[str]:
        """没有运行上下文的步骤记录；仍然可读，但不作为一次运行列出来。"""

        with self._lock:
            roots = self._roots()
            return sorted(item for item in self._action_ids() if run_root_of(item, roots) not in roots)

    def _roots(self) -> set[str]:
        placeholders = ",".join("?" for _ in RUN_ROOT_STAGES)
        rows = self._connection.execute(
            f"SELECT DISTINCT action_id FROM action_evidence WHERE stage IN ({placeholders})",
            tuple(sorted(RUN_ROOT_STAGES)),
        ).fetchall()
        return {str(row["action_id"]) for row in rows}

    def _action_ids(self) -> set[str]:
        rows = self._connection.execute("SELECT DISTINCT action_id FROM action_evidence").fetchall()
        return {str(row["action_id"]) for row in rows}

    def close(self) -> None:
        with self._lock:
            self._connection.close()
