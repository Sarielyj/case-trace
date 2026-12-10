"""L2 落库：GuiInteractor 把执行器记下的键鼠事件流写成 key_event 证据。

这条用例钉住的是"事件流真的进了证据库、且挂在步骤的 action_id 下"；
它只跑脚本后端，不连 Unity、不驱动真实界面。
"""

from __future__ import annotations

import sys
from pathlib import Path

from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.teaching.gui_executor import GuiExecutor, ScriptedBackend
from teaching_platform.teaching.step_runner import CalibrationProfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import run_unity_recipe  # noqa: E402


class _ClickableBackend(ScriptedBackend):
    """能按矩形点击的脚本后端：事件流才会走到 click/全选/键入/回车四件套。"""

    supports_field_click = True


class _Observer:
    """只实现 begin_step 的占位观察者：本用例不关心场景差分。"""

    def begin_step(self, step) -> None:
        self.step = step


def _profile() -> CalibrationProfile:
    return CalibrationProfile(
        menu_open_wait_ms=50,
        inspector_refresh_wait_ms=60,
        source="human_reference",
        reference="logs/p0-human-reference/U01/demo.mkv",
        window_title="Unity",
        fields={"name": {"x": 520, "y": 96, "w": 320, "h": 28, "ocr": "text"}},
    )


def _rename_step() -> dict:
    return {
        "step_id": "rename",
        "action": "unity.object.rename",
        "target": "RecipeCube",
        "parameters": {"name": "RecipeCube"},
    }


def test_interactor_records_key_events_under_the_step_action_id(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    interactor = run_unity_recipe.GuiInteractor(
        GuiExecutor(backend=_ClickableBackend()),
        _profile(),
        _Observer(),
        store=store,
        run_id="run-01",
    )

    result = interactor.perform("input_value", _rename_step())

    assert [event["kind"] for event in result["events"]] == ["click", "key", "type", "key"]
    rows = store.list_action("run-01-rename")
    assert [row["stage"] for row in rows] == ["key_event"]
    payload = rows[0]["payload"]
    assert payload["step_id"] == "rename"
    assert [event["kind"] for event in payload["events"]] == ["click", "key", "type", "key"]
    assert payload["events"][1]["keys"] == ["ctrl", "a"]
    store.close()


def test_interactor_without_store_leaves_no_evidence() -> None:
    interactor = run_unity_recipe.GuiInteractor(
        GuiExecutor(backend=_ClickableBackend()), _profile(), _Observer()
    )

    result = interactor.perform("input_value", _rename_step())

    assert len(result["events"]) == 4
