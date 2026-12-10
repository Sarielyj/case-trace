from __future__ import annotations

import pytest

from teaching_platform.evidence.store import EvidenceStore


def test_evidence_store_appends_action_records_in_order(tmp_path):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        store.append("action-1", "request", {"target": "P2Target"})
        store.append("action-1", "before", {"position": [0, 0, 0]})
        store.append("action-1", "result", {"success": True})

        records = store.list_action("action-1")

        assert [item["stage"] for item in records] == ["request", "before", "result"]
        assert records[0]["payload"] == {"target": "P2Target"}
    finally:
        store.close()


@pytest.mark.parametrize("payload", [{"value": float("nan")}, {"value": float("inf")}])
def test_evidence_store_rejects_non_json_numeric_values(tmp_path, payload):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        with pytest.raises(ValueError):
            store.append("action-1", "request", payload)
    finally:
        store.close()


def _seed(store, action_id, stages):
    for stage in stages:
        store.append(action_id, stage, {"stage": stage})


def test_runs_merges_step_records_into_their_run(tmp_path):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        _seed(store, "run-1", ["preflight", "runner_report"])
        _seed(store, "run-1-create", ["request", "result"])
        _seed(store, "run-1-move", ["request", "result"])

        runs = store.runs()

        assert len(runs) == 1
        assert runs[0]["run_id"] == "run-1"
        assert runs[0]["entries"] == 6
        assert runs[0]["actions"] == 3
        assert len(store.list_run("run-1")) == 6
    finally:
        store.close()


def test_runs_keeps_prefix_overlapping_runs_apart(tmp_path):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        _seed(store, "run-1", ["preflight"])
        _seed(store, "run-1-extra", ["preflight"])
        _seed(store, "run-1-extra-create", ["request"])
        _seed(store, "run-1-create", ["request"])

        runs = {item["run_id"]: item for item in store.runs()}

        assert set(runs) == {"run-1", "run-1-extra"}
        assert runs["run-1"]["actions"] == 2
        assert runs["run-1"]["entries"] == 2
        assert runs["run-1-extra"]["actions"] == 2
        assert [row["action_id"] for row in store.list_run("run-1-extra")] == [
            "run-1-extra",
            "run-1-extra-create",
        ]
    finally:
        store.close()


def test_runs_does_not_invent_runs_from_numeric_suffixes(tmp_path):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        _seed(store, "p3-live-20261114-11", ["preflight", "runner_report"])
        _seed(store, "p3-live-20261114-11-move", ["request"])

        runs = store.runs()

        assert [item["run_id"] for item in runs] == ["p3-live-20261114-11"]
        assert runs[0]["actions"] == 2
    finally:
        store.close()


def test_orphan_records_are_not_listed_as_runs(tmp_path):
    """只有步骤记录、没有运行上下文的 action_id 不能冒充一次运行。"""

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        _seed(store, "orphan-step", ["request", "result"])

        assert store.runs() == []
        assert store.orphan_action_ids() == ["orphan-step"]
        # 仍可按 id 读取，便于排查，只是不进入运行列表。
        assert [row["stage"] for row in store.list_run("orphan-step")] == ["request", "result"]
    finally:
        store.close()


def test_store_is_usable_from_another_thread(tmp_path):
    import threading

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        store.append("run-1", "preflight", {})
        errors = []

        def read():
            try:
                store.runs()
            except Exception as exc:  # pragma: no cover - 只为把异常带回主线程
                errors.append(exc)

        thread = threading.Thread(target=read)
        thread.start()
        thread.join()

        assert errors == []
    finally:
        store.close()


def test_unknown_stage_is_rejected_instead_of_silently_stored(tmp_path: Path) -> None:
    """写错阶段名要当场报错，否则时间线读不到、又查不出是谁写错了。"""

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    try:
        with pytest.raises(ValueError):
            store.append("run-a", "screnshot_before", {})
        assert store.append("run-a", "screenshot_before", {"ref": "a.png"}) == 1
        assert store.append("run-a", "visibility:entry", {"observed": True}) == 2
        assert store.append("run-a", "check_failed:retry_did_not_duplicate", {}) == 3
        assert [row["stage"] for row in store.list_run("run-a")] == [
            "screenshot_before",
            "visibility:entry",
            "check_failed:retry_did_not_duplicate",
        ]
    finally:
        store.close()
