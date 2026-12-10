"""`step_runner` 证据引用与配方动作集的回归用例（先红后绿）。

三个用例都是 **失败优先**：它们记录的是 2026-11-15 独立复验里发现的
真实缺口（详见 `docs/02-接口与验证/P6_step_runner_独立复验_2026-11-15.md`
的 B-1/B-3/B-4）。修好之后应删除 `xfail` 标记并让它们转正。
"""

from __future__ import annotations

import json

import pytest

from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.teaching.step_runner import CalibrationProfile, StepRunner

def _visibility_errors(store) -> list[str]:
    texts: list[str] = []
    for row in store.list_run(RUN_ID):
        if not str(row["stage"]).startswith("visibility:"):
            continue
        payload = row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])
        if payload.get("error"):
            texts.append(str(payload["error"]))
    return texts


VIS = {name: {"required": True} for name in ("entry", "target", "interaction", "commit", "result", "readability")}
RUN_ID = "agent2-ref"


def _step(action: str = "unity.object.create_primitive") -> dict:
    return {
        "step_id": "create",
        "action": action,
        "parameters": {"primitive": "cube", "name": "RefCube"},
        "visible_subactions": ["open_panel", "submit"],
        "visibility": VIS,
    }


def _recipe(action: str = "unity.object.create_primitive") -> dict:
    return {"recipe_id": "unity.gui.ref.v1", "version": 1, "steps": [_step(action)]}


def _window(action_id: str, channel: str = "gui") -> dict:
    return {
        "first_sequence": 1,
        "last_sequence": 5,
        "entries": [
            {
                "sequence": 2,
                "kind": "created",
                "object_name": "RefCube",
                "action_id": action_id,
                "input_channel": channel,
                "source": "action_executor",
            }
        ],
        "windows": [{"action_id": action_id, "input_channel": channel}],
    }


class _Interactor:
    def perform(self, subaction, step, *, calibration):
        return {"ok": True, "detail": subaction}


class _Observer:
    def __init__(self, evidence, changes):
        self.evidence = evidence
        self.changes = changes

    def observe(self, step, *, item, action_id=""):
        return {"observed": True, "detail": f"{item} 已发生", "evidence": list(self.evidence)}

    def read_state(self):
        return {}

    def collect_changes(self, after_sequence):
        return dict(self.changes)


def _run(tmp_path, *, evidence, changes, action="unity.object.create_primitive", allowed_actions=None):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    runner = StepRunner(
        store=store,
        interactor=_Interactor(),
        observer=_Observer(evidence, changes),
        recipe=_recipe(action),
        calibration=CalibrationProfile(),
        channel="gui",
        run_id=RUN_ID,
        allowed_actions=allowed_actions,
    )
    return runner.run(), store


def test_evidence_sequence_beyond_change_window_is_not_accepted(tmp_path):
    report, _ = _run(tmp_path, evidence=[10**9], changes=_window(f"{RUN_ID}-create"))

    assert report["steps"][0]["state"] != "passed", json.dumps(report["steps"][0], ensure_ascii=False)
    assert report["status"] == "failed"


def test_step_action_outside_recipe_actions_fails(tmp_path):
    # 这里把"配方动作集"取成显式白名单：只允许 create_primitive，
    # 但步骤声明了一个不在白名单里的动作。
    report, _ = _run(
        tmp_path,
        evidence=[2],
        changes=_window(f"{RUN_ID}-create"),
        action="unity.object.delete",
        allowed_actions=frozenset(
            {
                "unity.object.create_primitive",
                "unity.object.rename",
                "unity.transform.set",
                "unity.component.add",
                "unity.scene.save",
                "unity.scene.reopen",
            }
        ),
    )

    assert report["status"] == "failed", json.dumps({"status": report["status"], "gaps": report["gaps"]}, ensure_ascii=False)
    assert any(str(gap).startswith("unverified_action:") for gap in report["gaps"]), report["gaps"]


def test_run_meta_does_not_claim_demonstration_before_channels_are_known(tmp_path):
    hidden = _window(f"{RUN_ID}-create", channel="editor_api")
    report, store = _run(tmp_path, evidence=[2], changes=hidden)

    rows = store._connection.execute(
        "SELECT payload_json FROM action_evidence WHERE stage = 'run_meta' ORDER BY sequence"
    ).fetchall()
    meta = json.loads(rows[0]["payload_json"])

    assert report["demonstration"] is False
    assert meta.get("declared_demonstration", meta.get("demonstration")) is False, meta

def test_boolean_is_not_an_evidence_sequence(tmp_path):
    """ 在 Python 里等于 1，但它不是一条证据序号。"""

    report, store = _run(tmp_path, evidence=[True], changes=_window(f"{RUN_ID}-create"))

    step = report["steps"][0]
    assert step["state"] != "passed"
    errors = _visibility_errors(store)
    assert any("不是整数" in text for text in errors), errors


def test_evidence_row_owned_by_another_step_is_rejected(tmp_path):
    """证据库里确实有这条，但它属于别的步骤——不能借用。"""

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    foreign = store.append("someone-else", "step_request", {"note": "别的步骤"})
    runner = StepRunner(
        store=store,
        interactor=_Interactor(),
        observer=_Observer([foreign], _window(f"{RUN_ID}-create")),
        recipe=_recipe(),
        calibration=CalibrationProfile(),
        channel="gui",
        run_id=RUN_ID,
    )

    report = runner.run()

    step = report["steps"][0]
    assert step["state"] != "passed"
    errors = _visibility_errors(store)
    assert any("属于别的步骤" in text for text in errors), errors


def test_window_owned_by_another_step_is_needs_review(tmp_path):
    """窗口属于别步时不能静默 through：要标 needs_review 并留缺口。"""

    report, _ = _run(tmp_path, evidence=[2], changes=_window("other-run-create"))

    step = report["steps"][0]
    assert step["state"] != "passed"
    assert any(str(gap).startswith("foreign_window:") for gap in step["gaps"]), step["gaps"]
