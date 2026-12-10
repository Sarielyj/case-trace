"""帧窗口判定规则的契约测试（P6 ③/④）。

这里只测纯规则与 ``FrameWindow``：画面用合成 PNG，证据库用内存假实现，不连 Unity、
不驱动真实界面。重点钉住 ``commit`` 的两条路径——有 ``submit`` 时走回车，没有
``submit`` 的保存类动作退回 ``click_menu``，用**最后点击项**的标定矩形判提交。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import pytest

from teaching_platform.teaching import frame_evidence as fe

ROOT = Path(__file__).resolve().parents[2]
RECIPE = ROOT / "src/teaching_platform/teaching/recipes/unity/create-and-rename.json"

#: 合成画面尺寸；矩形都落在这个范围里。
WINDOW = (200, 120)
#: File 一级菜单矩形（点击它菜单才展开）。
FILE_MENU = (0, 0, 40, 20)
#: File→Save 菜单项矩形，也就是 click_menu 里最后点击的那一项。
SAVE_ITEM = (20, 40, 80, 16)
#: Inspector 名称框矩形（submit 路径的编辑字段）。
NAME_BOX = (10, 60, 80, 16)


class _Store:
    """只发号的内存证据库：判定吃的是帧数据，但帧行必须真的写下去。"""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def append(self, action_id: str, stage: str, payload: Mapping[str, Any]) -> int:
        self.rows.append({"action_id": action_id, "stage": stage, "payload": dict(payload)})
        return len(self.rows)


class _Capture:
    """合成画面采集器：白底；``fills`` 登记的 (子动作, 阶段) 在给定矩形里涂黑。"""

    def __init__(self, directory: Path, fills: Mapping[tuple[str, str], tuple[int, int, int, int]]) -> None:
        self.directory = Path(directory)
        self.fills = dict(fills)
        self.index = 0

    def __call__(self, step_id: str, subaction: str, phase: str, detail: str = "") -> str:
        from PIL import Image, ImageDraw  # noqa: PLC0415 - 可选依赖

        self.index += 1
        image = Image.new("L", WINDOW, color=255)
        fill = self.fills.get((subaction, phase))
        if fill is not None:
            x, y, w, h = fill
            ImageDraw.Draw(image).rectangle([x, y, x + w, y + h], fill=0)
        path = self.directory / f"{self.index:03d}-{step_id}-{subaction}-{phase}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path)
        return str(path)


def _calibration() -> Any:
    from teaching_platform.teaching.step_runner import CalibrationProfile

    return CalibrationProfile(
        menu_open_wait_ms=10,
        inspector_refresh_wait_ms=10,
        window_title="Unity",
        fields={
            "file_menu": {"x": FILE_MENU[0], "y": FILE_MENU[1], "w": FILE_MENU[2], "h": FILE_MENU[3], "ocr": "text"},
            "save_item": {"x": SAVE_ITEM[0], "y": SAVE_ITEM[1], "w": SAVE_ITEM[2], "h": SAVE_ITEM[3], "ocr": "text"},
            "name": {"x": NAME_BOX[0], "y": NAME_BOX[1], "w": NAME_BOX[2], "h": NAME_BOX[3], "ocr": "text"},
        },
    )


def _save_step() -> dict[str, Any]:
    return {"step_id": "save", "action": "unity.scene.save", "parameters": {"scene_resource_id": "Assets/Scenes/SampleScene.unity"}}


def _edit_step() -> dict[str, Any]:
    return {
        "step_id": "create",
        "action": "unity.object.create_primitive",
        "parameters": {"primitive": "cube", "name": "RecipeCubeNamed"},
    }


def _window(
    tmp_path: Path,
    *,
    fills: Mapping[tuple[str, str], tuple[int, int, int, int]] | None = None,
    outcomes: tuple[tuple[str, Mapping[str, Any]], ...] = (),
    probes: tuple[tuple[str, str], ...] = (),
) -> tuple[fe.FrameWindow, _Store]:
    """按顺序录若干子动作（before／after 各一帧）并记下结果。

    ``probes`` 是 ``(子动作, detail)``：在该子动作的 before 帧之后补一拍"菜单展开
    帧"，模拟 ``_probe_after_click`` 在点击每个菜单矩形后拍的画面。
    """

    pytest.importorskip("PIL.Image")
    store = _Store()
    capture = _Capture(tmp_path / "frames", fills or {})
    window = fe.FrameWindow(store, action_id="run-1-save", step_id="save", capture=capture)
    for name, outcome in outcomes:
        window.begin_subaction(name)
        for subaction, detail in probes:
            if subaction == name:
                window.shot(subaction, "probe", detail=detail)
        window.end_subaction(name, outcome)
    return window, store


def _record_click_event(window: fe.FrameWindow, store: _Store) -> None:
    window.record_events(
        store.append("run-1-save", "key_event", {"events": [{"kind": "click", "field": "file_menu"}]}),
        [{"kind": "click", "field": "file_menu"}],
    )


def _menu_outcome(fields: list[str], *, ok: bool = True) -> dict[str, Any]:
    return {"ok": ok, "detail": "click_menu 已执行", "click_menu": {"fields": fields, "step_id": "save"}}


def _judge_commit(window: fe.FrameWindow) -> dict[str, Any]:
    return fe.judge("commit", step=_save_step(), calibration=_calibration(), window=window)


# --------------------------------------------------------- commit：click_menu 回退


def test_commit_falls_back_to_menu_click_when_submit_is_absent(tmp_path):
    """保存类动作没有 submit：点最后一项菜单的画面变化就算提交发生，并留证据。"""

    window, store = _window(
        tmp_path,
        # 白底 before → after 在 Save 菜单项矩形里出现内容：这次点击在那一项上生效了。
        fills={("click_menu", "after"): SAVE_ITEM},
        outcomes=(("click_menu", _menu_outcome(["file_menu", "save_item"])),),
    )
    verdict = _judge_commit(window)

    assert verdict["observed"] is True, verdict
    assert "save_item" in verdict["detail"], verdict
    assert "click_menu" in verdict["detail"], verdict
    assert verdict["rule"] == fe.RULE_COMMIT_FALLBACK
    frames = [row for row in store.rows if row["stage"] == fe.FRAME_STAGE]
    assert len(verdict["evidence"]) == 2, verdict
    for sequence in verdict["evidence"]:
        # evidence 是证据库行号（append 的返回值），要能落到本窗口写的帧行上。
        assert 1 <= sequence <= len(store.rows), f"证据序号 {sequence} 越出本次写入的证据行"
        row = store.rows[sequence - 1]
        assert row["stage"] == fe.FRAME_STAGE, f"证据序号 {sequence} 不是帧行"
        assert row["payload"]["subaction"] == "click_menu"
    paired = {row["payload"]["phase"] for row in frames if row["payload"]["subaction"] == "click_menu"}
    assert paired == {"before", "after"}


def test_commit_fallback_fails_when_last_clicked_item_does_not_change(tmp_path):
    """最后点击项的矩形几乎没变 → 这次点击没有在画面上生效，判未提交而不是放过。"""

    window, _ = _window(
        tmp_path,
        # 变化发生在名称框，不在 Save 菜单项矩形里。
        fills={("click_menu", "after"): NAME_BOX},
        outcomes=(("click_menu", _menu_outcome(["file_menu", "save_item"])),),
    )
    verdict = _judge_commit(window)

    assert verdict["observed"] is False, verdict
    assert "save_item" in verdict["reason"], verdict
    assert "低于阈值" in verdict["reason"], verdict
    assert len(verdict["evidence"]) == 2, verdict


def test_commit_fallback_needs_paired_menu_frames(tmp_path):
    """只有 before 帧（没拍成 after）时留 None，并写明缺成对画面，不能冒充通过。"""

    window, _ = _window(
        tmp_path,
        fills={},
        outcomes=(("click_menu", _menu_outcome(["file_menu", "save_item"])),),
    )
    # 抹掉 after 帧，模拟截图失败只留下 before。
    frames = [shot for shot in window.shots() if shot.phase == "after"]
    assert frames, "合成采集器应当写出 after 帧"
    window._shots = [shot for shot in window._shots if shot.phase != "after"]

    verdict = _judge_commit(window)

    assert verdict["observed"] is None, verdict
    assert "成对画面" in verdict["reason"], verdict
    assert verdict["manual_review"] is True


def test_commit_fallback_needs_calibration_for_last_clicked_item(tmp_path):
    """最后点击项在标定档里没有矩形 → 无法定位，留 None 并点名是哪个字段。"""

    window, _ = _window(
        tmp_path,
        fills={("click_menu", "after"): SAVE_ITEM},
        outcomes=(("click_menu", _menu_outcome(["file_menu", "no_such_item"])),),
    )
    verdict = _judge_commit(window)

    assert verdict["observed"] is None, verdict
    assert "no_such_item" in verdict["reason"], verdict
    assert verdict["manual_review"] is True


def test_commit_fallback_reports_failed_menu_click(tmp_path):
    window, _ = _window(
        tmp_path,
        fills={},
        outcomes=(("click_menu", {**_menu_outcome(["file_menu", "save_item"], ok=False), "error": "NOT_READY"}),),
    )
    verdict = _judge_commit(window)

    assert verdict["observed"] is False, verdict
    assert "NOT_READY" in verdict["reason"], verdict


def test_commit_still_prefers_submit_over_menu_click(tmp_path):
    """同一窗口里既有 submit 也有 click_menu 时，仍按回车（编辑字段）判，不回退。"""

    window, _ = _window(
        tmp_path,
        fills={
            ("submit", "after"): NAME_BOX,
            # 菜单项矩形里也画一笔：如果误走回退，detail 里会出现 click_menu。
            ("click_menu", "after"): SAVE_ITEM,
        },
        outcomes=(
            ("click_menu", _menu_outcome(["file_menu", "save_item"])),
            ("submit", {"ok": True, "detail": "enter 已执行"}),
        ),
    )
    verdict = _judge_commit(window)

    assert verdict["observed"] is True, verdict
    assert "回车后" in verdict["detail"], verdict
    assert "click_menu" not in verdict["detail"], verdict
    assert verdict["rule"] == fe.RULE_COMMIT


def test_commit_without_any_submit_or_menu_stays_not_evaluated(tmp_path):
    window, _ = _window(tmp_path, fills={}, outcomes=(("show_result", {"ok": True}),))
    verdict = _judge_commit(window)

    assert verdict["observed"] is None, verdict
    assert verdict["manual_review"] is True
    assert "click_menu" in verdict["reason"], verdict


# ---------------------------------------- commit：回车几乎不重绘时用 read_back 补证


def test_commit_submit_uses_read_back_when_enter_barely_repaints(tmp_path):
    """真机实测回车前后字段区只差 0.16%：read_back 已读到提交值就按已提交记。"""

    window, _ = _window(
        tmp_path,
        # 回车只让 1 个像素变化：80*16=1280 里 1 个 → 0.08%，低于 0.5% 阈值。
        fills={("submit", "after"): (NAME_BOX[0], NAME_BOX[1], 0, 0)},
        outcomes=(
            ("submit", {"ok": True, "detail": "enter 已执行"}),
            (
                "read_back",
                {
                    "ok": True,
                    "read_back": {
                        "field": "name",
                        "channel": "screenshot+ocr",
                        "raw": "RecipeCubeNamed\n",
                        "normalised": "RecipeCubeNamed",
                        "expected": "RecipeCubeNamed",
                        "match": True,
                    },
                },
            ),
        ),
    )
    verdict = fe.judge("commit", step=_edit_step(), calibration=_calibration(), window=window)

    assert verdict["observed"] is True, verdict
    assert verdict["rule"] == fe.RULE_COMMIT_VIA_READ_BACK
    assert "read_back" in verdict["detail"], verdict
    assert "RecipeCubeNamed" in verdict["detail"], verdict
    assert len(verdict["evidence"]) == 3, verdict


def test_commit_submit_stays_failed_without_read_back_cover(tmp_path):
    """回车没重绘、read_back 也没读到值 → 判未提交，不能凭空放过。"""

    window, _ = _window(
        tmp_path,
        fills={("submit", "after"): (NAME_BOX[0], NAME_BOX[1], 0, 0)},
        outcomes=(("submit", {"ok": True, "detail": "enter 已执行"}),),
    )
    verdict = fe.judge("commit", step=_edit_step(), calibration=_calibration(), window=window)

    assert verdict["observed"] is False, verdict
    assert verdict["rule"] == fe.RULE_COMMIT
    assert "read_back" in verdict["reason"], verdict


# ------------------------------------- commit：菜单点开又点收时用菜单展开帧当 before


def test_commit_fallback_uses_menu_expanded_frame_when_clicks_cancel_out(tmp_path):
    """File→Save 点开再点收，before/after 落回同一像素：用菜单展开帧当 before。"""

    window, store = _window(
        tmp_path,
        # before/after 全白（菜单收起后画面和点之前一样），只有 probe 帧里菜单项可见。
        fills={("click_menu", "probe"): SAVE_ITEM},
        outcomes=(("click_menu", _menu_outcome(["file_menu", "save_item"])),),
        probes=(("click_menu", "file_menu"),),
    )
    verdict = _judge_commit(window)

    assert verdict["observed"] is True, verdict
    assert "菜单展开帧" in verdict["detail"], verdict
    assert "save_item" in verdict["detail"], verdict
    assert verdict["rule"] == fe.RULE_COMMIT_FALLBACK
    sequences = [row for row in store.rows if row["stage"] == fe.FRAME_STAGE]
    # 证据要落在"菜单展开帧→点击后帧"上，而不是几乎相同的 before/after。
    phases = [sequences[sequence - 1]["payload"]["phase"] for sequence in verdict["evidence"]]
    assert phases == ["probe", "after"], phases


def test_interaction_accepts_menu_expanded_frame(tmp_path):
    """保存的 click_menu 前后净变化只有 0.01%：菜单展开帧证明交互真的发生了。"""

    window, store = _window(
        tmp_path,
        fills={("click_menu", "probe"): SAVE_ITEM},
        outcomes=(("click_menu", _menu_outcome(["file_menu", "save_item"])),),
        probes=(("click_menu", "file_menu"),),
    )
    _record_click_event(window, store)
    verdict = fe.judge("interaction", step=_save_step(), calibration=_calibration(), window=window)

    assert verdict["observed"] is True, verdict
    assert "菜单展开帧" in verdict["detail"], verdict


# ------------------------------------------------------- 配方：不适用项要写明理由


def test_recipe_declares_not_applicable_with_reasons():
    """配方只为三个真不适用的项声明理由；commit 不在其中（它由 click_menu 回退判）。"""

    recipe = json.loads(RECIPE.read_text(encoding="utf-8"))
    steps = {step["step_id"]: step for step in recipe["steps"]}

    declared = {
        (step_id, item): spec
        for step_id, step in steps.items()
        for item, spec in step["visibility"].items()
        if not spec.get("required", True)
    }
    assert set(declared) == {
        ("rename", "entry"),
        ("save", "target"),
        ("save", "readability"),
    }, declared
    for (step_id, item), spec in declared.items():
        reason = str(spec.get("not_applicable_reason") or "").strip()
        assert reason, f"{step_id}.{item} 声明不适用却没有写理由"
        assert len(reason) <= 500, f"{step_id}.{item} 的理由超长：{len(reason)}"
    assert steps["save"]["visibility"]["commit"].get("required") is True
