"""标定辅助的单元测试：矩形换算、标定档组装、逐字段复验、草稿放行。

这些用例不需要桌面：拖拽被换成"直接给四个数"，截图被换成"返回固定图片"。
真正需要人拖鼠标的部分在 `scripts/calibrate_unity.py`，用集成测试覆盖。
"""

from __future__ import annotations

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.teaching.calibration_tools import (
    MIN_RECT_PX,
    FieldSpec,
    build_profile,
    fields_from_specs,
    normalise_rect,
    region_for_field,
    summarize_verification,
    verify_profile,
)
from teaching_platform.teaching.gui_executor import GuiExecutor, ScriptedBackend, WindowInfo
from teaching_platform.teaching.step_runner import CalibrationProfile, FieldRegion


def test_normalise_rect_accepts_both_drag_directions() -> None:
    assert normalise_rect(10, 20, 110, 60) == (10, 20, 100, 40)
    assert normalise_rect(110, 60, 10, 20) == (10, 20, 100, 40)


def test_region_for_field_is_relative_to_window() -> None:
    region = region_for_field((300, 400, 120, 24), (200, 300), (800, 600), kind="text", name="name")

    assert (region.x, region.y, region.w, region.h) == (100, 100, 120, 24)
    assert region.kind == "text"


def test_region_for_field_clips_to_window_edges() -> None:
    # 框有一半在窗口外：夹回窗口内，不报错，但只保留窗口内那部分。
    region = region_for_field((150, 100, 200, 40), (200, 50), (300, 200), kind="vector", name="position")

    assert (region.x, region.y, region.w, region.h) == (0, 50, 150, 40)


def test_tiny_drag_is_rejected() -> None:
    with pytest.raises(ValueError):
        region_for_field((10, 10, MIN_RECT_PX - 1, 40), (0, 0), (800, 600), name="position")


def test_drag_mostly_outside_window_is_rejected() -> None:
    with pytest.raises(ValueError):
        region_for_field((1000, 900, 40, 20), (0, 0), (300, 200), name="name")


def test_build_profile_marks_manual_source_and_is_not_calibrated() -> None:
    profile = build_profile(
        "Unity",
        {"name": FieldRegion(10, 10, 100, 20)},
        source="manual",
        reference="手工框选 2026-11-15",
    )

    assert profile.source == "manual"
    assert profile.calibrated is False
    assert profile.ocr.configured is True


def test_build_profile_refuses_empty_fields() -> None:
    with pytest.raises(ValueError):
        build_profile("Unity", {})


def test_fields_from_specs_filters_and_reports_unknown() -> None:
    picked = fields_from_specs(["position", "scale"])
    assert [spec.name for spec in picked] == ["position", "scale"]
    assert isinstance(picked[0], FieldSpec)

    with pytest.raises(ValueError) as excinfo:
        fields_from_specs(["positon"])
    assert "positon" in str(excinfo.value)


class _FakeRecognizer:
    """按调用顺序吐预设文本，用来模拟"框偏了/框对了"。"""

    available = True
    reason = ""

    def __init__(self, texts: list[str]) -> None:
        self._texts = list(texts)

    def read(self, image, kind: str) -> str:  # noqa: ARG002 - 接口形状由真实实现决定
        return self._texts.pop(0) if self._texts else ""


def _screenshot(_region):
    return object()


def test_verify_profile_accepts_readable_fields() -> None:
    profile = build_profile(
        "Unity",
        {
            "name": FieldRegion(0, 0, 100, 20, "text"),
            "position": FieldRegion(0, 30, 200, 20, "vector"),
        },
    )
    recognizer = _FakeRecognizer(["Cube", "X 1.25  Y 2  Z -0.75"])

    report = verify_profile(profile, recognizer, _screenshot)

    assert [item["ok"] for item in report] == [True, True]
    assert report[1]["normalised"] == [1.25, 2.0, -0.75]
    assert summarize_verification(report)["ok"] is True


def test_verify_profile_flags_empty_and_partial_reads() -> None:
    profile = build_profile(
        "Unity",
        {
            "name": FieldRegion(0, 0, 100, 20, "text"),
            "position": FieldRegion(0, 30, 200, 20, "vector"),
        },
    )
    # 第一块没字，第二块只盖住 X：都能读出来，但都不能用。
    recognizer = _FakeRecognizer(["   ", "X 1.25"])

    report = verify_profile(profile, recognizer, _screenshot)

    assert [item["ok"] for item in report] == [False, False]
    assert "三个" in report[1]["reason"]
    summary = summarize_verification(report)
    assert summary["failed"] == ["name", "position"]


def test_verify_profile_reports_missing_recognizer_instead_of_empty_text() -> None:
    profile = build_profile("Unity", {"name": FieldRegion(0, 0, 100, 20)})

    class _Dead:
        available = False
        reason = "没有语言包"

    report = verify_profile(profile, _Dead(), _screenshot)

    assert report[0]["ok"] is False
    assert "没有语言包" in report[0]["reason"]


def test_manual_calibration_is_refused_unless_draft_is_allowed() -> None:
    profile = CalibrationProfile(
        source="manual",
        reference="scripts/calibrate_unity.py",
        window_title="Unity",
        fields={"name": FieldRegion(10, 10, 100, 20)},
    )
    step = {
        "step_id": "rename",
        "action": "unity.object.rename",
        "target": "RecipeCube",
        "parameters": {"name": "RecipeCube"},
    }

    strict = GuiExecutor(backend=ScriptedBackend(window=WindowInfo(title="Unity")), recognizer=_FakeRecognizer(["Cube"]))
    with pytest.raises(PlatformError) as excinfo:
        strict.perform("read_back", step, calibration=profile)
    assert excinfo.value.details[0]["code"] == "CALIBRATION_MISSING"

    # 放行时必须把"这是草稿"写进结果，不能悄悄当成已标定。
    lenient = GuiExecutor(
        backend=ScriptedBackend(window=WindowInfo(title="Unity")),
        recognizer=_FakeRecognizer(["RecipeCube"]),
        allow_draft=True,
    )
    result = lenient.perform("read_back", step, calibration=profile)

    assert result["calibration_draft"] is True
    assert result["calibration_source"] == "manual"
    assert result["read_back"]["match"] is True
