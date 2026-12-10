"""界面执行器的单元测试：未标定拒绝、子动作映射、窗口与参数缺失。"""

from __future__ import annotations

from pathlib import Path

import pytest

# GUI 执行器的读回路径要走 pillow 做图像预处理；pillow 属于可选 extras 里的 gui 组。
# 没装 extras 时整个模块跳过，而不是把"缺依赖"报成产品缺陷。
pytest.importorskip("PIL", reason="GUI 执行器需要 gui 附加依赖（pillow）")

from teaching_platform.core.errors import PlatformError
from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.teaching.gui_executor import (
    GuiExecutor,
    ScriptedBackend,
    WindowInfo,
    _correct_numeric_text,
    _input_field,
    _menu_path,
    _normalise_readback,
)
from teaching_platform.teaching.planner import load_recipe
from teaching_platform.teaching.step_runner import CalibrationProfile, StepRunner


CALIBRATED = CalibrationProfile(
    menu_open_wait_ms=900,
    inspector_refresh_wait_ms=700,
    focus_switch_strategy="keyboard",
    source="human_reference",
    reference="logs/p0-human-reference/U01/demo.mkv",
)

UNCALIBRATED = CalibrationProfile(
    menu_open_wait_ms=1500,
    inspector_refresh_wait_ms=1500,
    focus_switch_strategy="keyboard",
)


def _create_step() -> dict:
    return {
        "step_id": "create",
        "action": "unity.object.create_primitive",
        "menu_path": "GameObject/3D Object/Cube",
        "target": "RecipeCube",
        "parameters": {"name": "RecipeCube", "primitive": "cube", "position": [0, 0.5, 0]},
    }


def test_uncalibrated_executor_refuses_before_touching_the_window() -> None:
    backend = ScriptedBackend()
    executor = GuiExecutor(backend=backend)

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("open_panel", _create_step(), calibration=UNCALIBRATED)

    assert excinfo.value.code == "NOT_READY"
    assert excinfo.value.details[0]["code"] == "CALIBRATION_MISSING"
    assert "未执行" in excinfo.value.message
    # 连窗口都没查：拒绝发生在任何界面动作之前。
    assert backend.calls == []


def test_calibrated_executor_walks_the_recipe_step_through_the_backend() -> None:
    backend = ScriptedBackend(window=WindowInfo(title="Unity", focused=False))
    executor = GuiExecutor(backend=backend)

    executor.perform("open_panel", _create_step(), calibration=CALIBRATED)
    executor.perform("input_value", _create_step(), calibration=CALIBRATED)
    executor.perform("submit", _create_step(), calibration=CALIBRATED)

    assert backend.calls[0] == ("find_window", "Unity")
    assert backend.calls[1] == ("focus", "Unity")
    assert ("open_menu", ["GameObject", "3D Object", "Cube"]) in backend.calls
    assert ("input_value", ("name", "RecipeCube")) in backend.calls
    assert ("press_enter", None) in backend.calls
    assert ("wait", 900) in backend.calls
    assert ("wait", 700) in backend.calls
    assert executor.calls == ["open_panel", "input_value", "submit"]


def test_missing_window_is_reported_instead_of_clicking_elsewhere() -> None:
    backend = ScriptedBackend(window=None)
    executor = GuiExecutor(backend=backend)

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("open_panel", _create_step(), calibration=CALIBRATED)

    assert excinfo.value.code == "NOT_READY"
    assert excinfo.value.details[0]["code"] == "WINDOW_NOT_FOUND"


def test_unknown_subaction_is_refused() -> None:
    executor = GuiExecutor(backend=ScriptedBackend())

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("hand_wave", _create_step(), calibration=CALIBRATED)

    assert excinfo.value.code == "UNSUPPORTED_CAPABILITY"
    assert excinfo.value.details[0]["code"] == "SUBACTION_UNKNOWN"


def test_menu_path_may_be_a_list_and_is_rejected_when_missing() -> None:
    assert _menu_path({"menu_path": ["GameObject", "3D Object", "Cube"]}) == [
        "GameObject",
        "3D Object",
        "Cube",
    ]
    assert _menu_path({"menu_path": "GameObject/3D Object/Cube"}) == [
        "GameObject",
        "3D Object",
        "Cube",
    ]
    with pytest.raises(PlatformError) as excinfo:
        _menu_path({"menu_path": ""})
    assert excinfo.value.details[0]["code"] == "MENU_PATH_MISSING"


def test_input_field_falls_back_to_vectors() -> None:
    assert _input_field({"parameters": {"name": "A"}}) == ("name", "A")
    assert _input_field({"parameters": {"position": [1, 2, 3]}}) == ("position", "1,2,3")
    assert _input_field({"parameters": {"scale": [1, 1, 2]}}) == ("scale", "1,1,2")
    with pytest.raises(PlatformError) as excinfo:
        _input_field({"parameters": {}})
    assert excinfo.value.details[0]["code"] == "INPUT_VALUE_MISSING"


def test_select_object_without_target_is_refused() -> None:
    step = {"step_id": "rename", "action": "unity.object.rename", "parameters": {"name": "B"}}
    executor = GuiExecutor(backend=ScriptedBackend())

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("select_object", step, calibration=CALIBRATED)

    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert excinfo.value.details[0]["code"] == "TARGET_MISSING"


class _EmptyReadBack(ScriptedBackend):
    def read_back(self, field_name: str) -> str:  # type: ignore[override]
        self.calls.append(("read_back", field_name))
        return None  # type: ignore[return-value]


def test_read_back_without_value_is_not_treated_as_success() -> None:
    executor = GuiExecutor(backend=_EmptyReadBack())

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("read_back", _create_step(), calibration=CALIBRATED)

    assert excinfo.value.code == "NOT_READY"
    assert excinfo.value.details[0]["code"] == "READBACK_EMPTY"


class _ScriptedInteractor:
    def __init__(self, executor: GuiExecutor) -> None:
        self.executor = executor
        self.subactions: list[str] = []

    def perform(self, subaction, step, *, calibration):
        self.subactions.append(subaction)
        return self.executor.perform(subaction, step, calibration=calibration)


class _GuiObserver:
    """只回答"这一项发生了"，并给一个真实存在的证据序号。"""

    STEP_IDS = ("create", "rename", "save")

    def __init__(self, *, sequence: int = 1, store=None) -> None:
        self.sequence = sequence
        self.store = store
        self.calls = 0

    def observe(self, step, *, item, action_id=""):
        if self.store is not None:
            sequence = self.store.append(
                action_id or "unknown",
                "visibility_proof",
                {"item": item, "detail": f"{item} 已在界面看到"},
            )
            return {"observed": True, "evidence": [sequence], "detail": f"{item} 已在界面看到"}
        return {"observed": True, "evidence": [self.sequence], "detail": f"{item} 已在界面看到"}

    def read_state(self):
        return {"objects": [{"name": "RecipeCube"}]}

    def collect_changes(self, after_sequence: int):
        if self.calls == 0:
            # 第一次是基线采样：干净场景，没有窗口。
            self.calls = 1
            return {"epoch": 3, "first_sequence": 0, "last_sequence": after_sequence, "count": 0, "entries": [], "windows": []}
        self.sequence += 1
        step_id = self.STEP_IDS[min(self.calls - 1, len(self.STEP_IDS) - 1)]
        self.calls += 1
        action_id = f"run-gui-{step_id}"
        return {
            "epoch": 3,
            "first_sequence": self.sequence,
            "last_sequence": self.sequence,
            "count": 1,
            " dropped": 0,
            "entries": [
                {
                    "sequence": self.sequence,
                    "kind": "created",
                    "object_name": "RecipeCube",
                    "action_id": action_id,
                    "input_channel": "gui",
                }
            ],
            "windows": [{"action_id": action_id, "input_channel": "gui"}],
        }


def test_scripted_gui_executor_drives_step_runner_end_to_end(tmp_path) -> None:
    """脚本化后端把整份配方跑通：通道是 gui、声明的项 pass、演示成立。"""

    recipe = load_recipe(_recipe_path())
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    backend = _ClickableBackend(window=WindowInfo(title="Unity"))
    runner = StepRunner(
        store=store,
        interactor=_ScriptedInteractor(GuiExecutor(backend=backend)),
        observer=_GuiObserver(store=store),
        recipe=recipe,
        calibration=_with_menu(CALIBRATED),
        run_id="run-gui",
    )

    report = runner.run()

    assert report["status"] == "passed", report.get("steps")
    assert report["demonstration"] is True, report
    assert report["channel"] == "gui"
    assert report["calibration"]["source"] == "human_reference"
    declared_not_applicable = {
        step["step_id"]: {
            name for name, spec in step["visibility"].items() if not spec.get("required", True)
        }
        for step in recipe["steps"]
    }
    for step in report["steps"]:
        assert step["channel"] == "gui", step
        # 形状约定：`visibility` 是「项名 → 状态串」，明细在 `visibility_details`（B-6）。
        assert step["visibility"] == step["visibility_states"], step
        for name, item in step["visibility_details"].items():
            if name in declared_not_applicable[step["step_id"]]:
                # 配方声明不适用：留 not_evaluated + 理由，不算缺口。
                assert item["state"] == step["visibility"][name] == "not_evaluated", (
                    step["step_id"],
                    name,
                    item,
                )
                assert item["reason"], (step["step_id"], name, item)
                continue
            assert item["state"] == step["visibility"][name] == "pass", (step["step_id"], name, item)
    # 配方声明的是 click_menu（按标定矩形逐个点击），不是键盘式 open_menu：
    # 第一步应依次点到 game_object_menu / 3d_object_item / cube_item 三块区域。
    clicks = [call[1] for call in backend.calls if call[0] == "click_field"]
    assert len(clicks) >= 3, backend.calls
    assert [region.x for region in clicks[:3]] == [240, 240, 420], clicks[:3]
    assert ("open_menu", ["GameObject", "3D Object", "Cube"]) not in backend.calls
    store.close()


def _recipe_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "src"
        / "teaching_platform"
        / "teaching"
        / "recipes"
        / "unity"
        / "create-and-rename.json"
    )


# --- calibration/v2：字段区域 + 识别读回 -------------------------------------------------

from teaching_platform.teaching.step_runner import load_calibration, save_calibration  # noqa: E402


def _calibrated_with_fields() -> CalibrationProfile:
    return CalibrationProfile(
        menu_open_wait_ms=900,
        inspector_refresh_wait_ms=700,
        source="human_reference",
        reference="logs/p0-human-reference/U01/2026-11-20-chen-1440.mkv",
        window_title="Unity",
        timecodes={"menu_open": "00:03:12-00:03:18"},
        fields={
            "name": {"x": 520, "y": 96, "w": 320, "h": 28, "ocr": "text"},
            "position": {"x": 520, "y": 210, "w": 420, "h": 28, "ocr": "vector"},
        },
        ocr={"engine": "tesseract", "lang": "chi_sim+eng", "psm": 7},
    )


class _FakeRecognizer:
    available = True

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[tuple[str, object]] = []

    def read(self, image: object, kind: str) -> str:
        self.calls.append((kind, image))
        return self.text


class _RealLikeBackend(ScriptedBackend):
    """模拟真实后端：不能自己回答读回，只能截图。"""

    supports_backend_readback = False


def test_calibration_json_roundtrip_keeps_field_regions(tmp_path) -> None:
    path = save_calibration(_calibrated_with_fields(), tmp_path / "calibration.json")
    loaded = load_calibration(path)

    assert loaded.calibrated is True
    region = loaded.field_region("position")
    assert region is not None and region.is_vector and region.w == 420
    assert loaded.ocr.engine == "tesseract"
    assert loaded.timecodes["menu_open"] == "00:03:12-00:03:18"


def test_missing_calibration_file_is_reported_not_defaulted(tmp_path) -> None:
    with pytest.raises(PlatformError) as excinfo:
        load_calibration(tmp_path / "nope.json")

    assert excinfo.value.code == "NOT_READY"
    assert excinfo.value.details[0]["code"] == "CALIBRATION_MISSING"


def test_invalid_calibration_file_is_reported(tmp_path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(PlatformError) as excinfo:
        load_calibration(path)

    assert excinfo.value.details[0]["code"] == "CALIBRATION_INVALID"


def test_readback_uses_calibrated_region_and_matches_expected() -> None:
    backend = ScriptedBackend()
    executor = GuiExecutor(backend=backend, recognizer=_FakeRecognizer("RecipeCube"))

    result = executor.perform("read_back", _create_step(), calibration=_calibrated_with_fields())

    assert result["read_back"]["match"] is True
    assert result["read_back"]["channel"] == "screenshot+ocr"
    assert [name for name, _ in backend.calls].count("screenshot") == 1
    assert backend.calls[0][0] == "find_window"


def test_readback_reports_mismatch_instead_of_passing() -> None:
    executor = GuiExecutor(backend=ScriptedBackend(), recognizer=_FakeRecognizer("OtherCube"))

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("read_back", _create_step(), calibration=_calibrated_with_fields())

    assert excinfo.value.code == "VERIFICATION_FAILED"
    assert excinfo.value.details[0]["code"] == "READBACK_MISMATCH"


def test_readback_without_recognizer_is_not_treated_as_success() -> None:
    executor = GuiExecutor(backend=ScriptedBackend())

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("read_back", _create_step(), calibration=_calibrated_with_fields())

    assert excinfo.value.code == "UNSUPPORTED_CAPABILITY"
    assert excinfo.value.details[0]["code"] == "READBACK_OCR_UNAVAILABLE"


def test_readback_without_field_region_is_refused_on_real_backend() -> None:
    executor = GuiExecutor(backend=_RealLikeBackend(), recognizer=_FakeRecognizer("RecipeCube"))

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("read_back", _create_step(), calibration=CALIBRATED)

    assert excinfo.value.code == "NOT_READY"
    assert excinfo.value.details[0]["code"] == "FIELD_NOT_CALIBRATED"


def test_vector_readback_tolerates_ocr_spacing_and_rejects_drift() -> None:
    step = {
        "step_id": "transform",
        "action": "unity.transform.set",
        "target": "RecipeCube",
        "parameters": {"position": [0.25, 2, -0.75]},
    }
    ok = GuiExecutor(backend=ScriptedBackend(), recognizer=_FakeRecognizer("0.25   2   -0.75"))
    result = ok.perform("read_back", step, calibration=_calibrated_with_fields())
    assert result["read_back"]["match"] is True

    drifted = GuiExecutor(backend=ScriptedBackend(), recognizer=_FakeRecognizer("0.30 2 -0.75"))
    with pytest.raises(PlatformError) as excinfo:
        drifted.perform("read_back", step, calibration=_calibrated_with_fields())
    assert excinfo.value.details[0]["code"] == "READBACK_MISMATCH"


# --- 读回诊断：失败也要能说清"看的是哪块、看见了什么、期望什么" ---------------


def test_readback_success_carries_full_diagnostics() -> None:
    executor = GuiExecutor(backend=ScriptedBackend(), recognizer=_FakeRecognizer("RecipeCube"))

    result = executor.perform("read_back", _create_step(), calibration=_calibrated_with_fields())

    read_back = result["read_back"]
    for key in ("field", "region", "raw", "normalised", "expected", "match"):
        assert key in read_back, key
    assert read_back["field"] == "name"
    assert read_back["raw"] == "RecipeCube"
    assert read_back["expected"] == "RecipeCube"
    assert read_back["match"] is True


def test_readback_mismatch_error_carries_raw_expected_match_and_region() -> None:
    """P6 真机只留一个 VERIFICATION_FAILED 无法排查；错误体必须自证。"""

    executor = GuiExecutor(backend=ScriptedBackend(), recognizer=_FakeRecognizer("OtherCube"))

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("read_back", _create_step(), calibration=_calibrated_with_fields())

    detail = excinfo.value.details[0]
    assert detail["code"] == "READBACK_MISMATCH"
    assert detail["field"] == "name"
    assert detail["raw"] == "OtherCube"
    assert detail["normalised"] == "OtherCube"
    assert detail["expected"] == "RecipeCube"
    assert detail["match"] is False
    assert detail["region"] == {"x": 520, "y": 96, "w": 320, "h": 28, "ocr": "text"}


def test_readback_ocr_unavailable_error_carries_region_and_expected() -> None:
    """连识别引擎都没有时，也要说清"本来想读哪块、期望什么"。"""

    executor = GuiExecutor(backend=ScriptedBackend())

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("read_back", _create_step(), calibration=_calibrated_with_fields())

    detail = excinfo.value.details[0]
    assert detail["code"] == "READBACK_OCR_UNAVAILABLE"
    assert detail["field"] == "name"
    assert detail["region"]["x"] == 520
    assert detail["expected"] == "RecipeCube"
    assert detail["raw"] is None
    assert detail["match"] is None
    assert detail["capability"] == "ocr"


def _run_recipe_with_recognizer(tmp_path, recognizer):
    """用带字段矩形与菜单矩形的标定档跑整份配方，专门看读回诊断有没有进证据。"""

    store = EvidenceStore(tmp_path / "readback-diagnostics.sqlite3")
    runner = StepRunner(
        store=store,
        interactor=_ScriptedInteractor(
            GuiExecutor(
                backend=ScriptedBackend(window=WindowInfo(title="Unity")),
                recognizer=recognizer,
            )
        ),
        observer=_GuiObserver(store=store),
        recipe=load_recipe(_recipe_path()),
        calibration=_with_menu(_calibrated_with_fields()),
        run_id="run-gui",
    )
    return runner.run(), store


def test_step_summary_and_step_result_keep_readback_diagnostics_on_mismatch(tmp_path) -> None:
    """step_runner 不能把子动作的额外字段裁掉：摘要与 step_result 都要留诊断。"""

    report, store = _run_recipe_with_recognizer(tmp_path, _FakeRecognizer("OtherCube"))

    step = report["steps"][0]
    assert step["state"] == "failed"
    entry = next(item for item in step["subactions"] if item["subaction"] == "read_back")
    assert entry["ok"] is False
    assert entry["error"] == "VERIFICATION_FAILED"
    assert entry["field"] == "name"
    assert entry["raw"] == "OtherCube"
    assert entry["expected"] == "RecipeCube"
    assert entry["match"] is False
    assert entry["error_details"]["code"] == "READBACK_MISMATCH"
    assert "OtherCube" in entry["error_message"]

    step_results = [
        event["payload"]
        for event in store.list_run("run-gui")
        if event["stage"] == "step_result"
    ]
    assert step_results, "step_result 证据缺失"
    result_entries = [
        item
        for payload in step_results
        for item in payload.get("subactions") or []
        if item.get("subaction") == "read_back"
    ]
    assert result_entries, "step_result 里没有 read_back 子动作"
    assert result_entries[0]["raw"] == "OtherCube"
    assert result_entries[0]["expected"] == "RecipeCube"
    assert result_entries[0]["match"] is False
    store.close()


def test_step_summary_keeps_read_back_payload_on_success(tmp_path) -> None:
    """成功时同样要把 read_back 原始载荷留在摘要里，而不是只剩 detail。"""

    report, store = _run_recipe_with_recognizer(tmp_path, _FakeRecognizer("RecipeCube"))

    entry = next(
        item
        for item in report["steps"][0]["subactions"]
        if item["subaction"] == "read_back"
    )
    assert entry["ok"] is True
    assert entry["read_back"]["raw"] == "RecipeCube"
    assert entry["read_back"]["expected"] == "RecipeCube"
    assert entry["read_back"]["match"] is True
    store.close()


def test_step_summary_visibility_shape_is_states_not_details(tmp_path) -> None:
    """锁死形状：visibility 是「项名 → 状态串」，明细只在 visibility_details。"""

    report, store = _run_via_step_runner(tmp_path)

    step = report["steps"][0]
    assert isinstance(step["visibility"], dict)
    assert isinstance(step["visibility"]["entry"], str)
    assert step["visibility_details"]["entry"]["state"] == step["visibility"]["entry"]
    assert step["visibility_states"] == step["visibility"]
    store.close()


def _run_via_step_runner(tmp_path):
    from teaching_platform.evidence.store import EvidenceStore as _Store
    from teaching_platform.teaching.step_runner import StepRunner

    store = _Store(tmp_path / "visibility-shape.sqlite3")
    runner = StepRunner(
        store=store,
        interactor=_ScriptedInteractor(GuiExecutor(backend=ScriptedBackend(window=WindowInfo(title="Unity")))),
        observer=_GuiObserver(),
        recipe=load_recipe(_recipe_path()),
        calibration=CALIBRATED,
        run_id="run-shape",
    )
    return runner.run(), store


class _BlindBackend(ScriptedBackend):
    """抢不到前台：focus 明说没成。"""

    def focus(self, window: WindowInfo) -> bool:
        super().focus(window)
        return False


class _HiddenBackend(ScriptedBackend):
    """窗口不可见：已最小化或被遮挡。"""

    supports_backend_readback = False

    def is_visible(self, window: WindowInfo) -> bool:
        return False


def _rename_step() -> dict:
    return {
        "step_id": "rename",
        "action": "unity.object.rename",
        "target": "RecipeCube",
        "parameters": {"name": "RecipeCube"},
    }


def test_typing_is_refused_when_window_cannot_take_foreground() -> None:
    """键入类子动作没有前台就不做——按键会落到别的窗口上。"""

    executor = GuiExecutor(
        backend=_BlindBackend(window=WindowInfo(title="Unity", focused=False)),
        recognizer=_FakeRecognizer("RecipeCube"),
    )

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("input_value", _rename_step(), calibration=_calibrated_with_fields())

    assert excinfo.value.code == "NOT_READY"
    assert excinfo.value.details[0]["code"] == "FOCUS_FAILED"


def test_read_back_does_not_require_foreground() -> None:
    """只"看"的子动作不要求前台：证据是截到的画面本身。"""

    executor = GuiExecutor(
        backend=_BlindBackend(window=WindowInfo(title="Unity", focused=False)),
        recognizer=_FakeRecognizer("RecipeCube"),
    )

    result = executor.perform("read_back", _rename_step(), calibration=_calibrated_with_fields())

    assert result["read_back"]["match"] is True
    assert result["focused"] is False


def test_read_back_is_refused_when_window_is_not_visible() -> None:
    executor = GuiExecutor(
        backend=_HiddenBackend(window=WindowInfo(title="Unity", focused=True)),
        recognizer=_FakeRecognizer("RecipeCube"),
    )

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("read_back", _rename_step(), calibration=_calibrated_with_fields())

    assert excinfo.value.details[0]["code"] == "WINDOW_NOT_VISIBLE"


def test_numeric_readback_corrects_known_ocr_confusions_and_records_them() -> None:
    """@/O 认成 0 是 OCR 常态：纠正可以，但要留痕。"""

    assert _normalise_readback("@.25 2 -@.75", "vector") == (0.25, 2.0, -0.75)
    text, notes = _correct_numeric_text("@.25 O")
    assert text.startswith("0.25")
    assert "@->0" in notes and "O->0" in notes
    # 文本字段不受数字纠错影响：名字里出现 O 不能被改成 0。
    assert _normalise_readback("RecipeCube", "text") == "RecipeCube"

    step = {
        "step_id": "set-position",
        "action": "unity.transform.set",
        "target": "RecipeCube",
        "parameters": {"position": [0.25, 2, -0.75]},
    }
    executor = GuiExecutor(backend=ScriptedBackend(), recognizer=_FakeRecognizer("@.25 2 -@.75"))
    result = executor.perform("read_back", step, calibration=_calibrated_with_fields())

    assert result["read_back"]["match"] is True
    assert result["read_back"]["ocr_corrections"] == ["@->0"]
    assert result["read_back"]["raw"] == "@.25 2 -@.75"


def test_prepare_image_upscales_small_field_crops() -> None:
    """14px 的 Inspector 字太小，tesseract 会把「Z 0」读成「Z\\0」；先放大再读。"""

    from PIL import Image

    from teaching_platform.teaching.gui_executor import _prepare_image

    small = Image.new("RGB", (120, 20), "white")
    prepared = _prepare_image(small)
    assert prepared.mode == "L"
    assert prepared.size == (240, 40)

    # 已经够大的图不再放大：放大只会拖慢速度，不会提高准确率。
    tall = Image.new("RGB", (120, 80), "white")
    assert _prepare_image(tall).size == (120, 80)

    # 不是图像对象时原样返回，让 read() 自己报错，而不是在这里抛 TypeError。
    assert _prepare_image(b"not-an-image") == b"not-an-image"


def test_prepare_image_uses_bicubic_and_honours_factor() -> None:
    """2 倍 LANCZOS 会把「1.25」读成「25)」，同一张图 BICUBIC 是「1.25」；倍率要能调。"""

    from PIL import Image

    from teaching_platform.teaching.gui_executor import _prepare_image

    small = Image.new("RGB", (105, 32), "white")
    assert _prepare_image(small).size == (210, 64)
    assert _prepare_image(small, factor=3).size == (315, 96)
    # factor=1 就是不放大，只做灰度与对比度。
    assert _prepare_image(small, factor=1).size == (105, 32)


def test_looks_clean_accepts_a_bare_number_and_rejects_leftovers() -> None:
    """标量字段里除了那一个数不该有别的东西；向量行带标签是正常的。"""

    from teaching_platform.teaching.gui_executor import _looks_clean

    assert _looks_clean("1.25", "scalar")
    assert _looks_clean("-0.75\n", "scalar")
    # 少了小数点前的 1，就是"看着有个数、其实不是那个数"，必须判为不干净。
    assert not _looks_clean("25)", "scalar")
    # 把左边的轴标签也框进来了：能取到数，但不是干净的字段读数。
    assert not _looks_clean("-0.75 |", "scalar")
    assert _looks_clean("X 1.25 Y 2 Z -0.75", "vector")
    assert not _looks_clean("X 1.25 Y 2", "vector")
    assert _looks_clean("HumanCube", "text")
    assert not _looks_clean("   ", "text")


def test_window_class_is_empty_for_unknown_handle() -> None:
    from teaching_platform.teaching.gui_executor import _window_class

    assert _window_class(0) == ""


class _ClickableBackend(ScriptedBackend):
    """真后端才有坐标：这里把"能点"这条能力打开，用来验证点中再键入的顺序。"""

    supports_field_click = True


def _transform_step(position: list[float]) -> dict:
    return {
        "step_id": "move",
        "action": "unity.transform.set",
        "target": "RecipeCube",
        "parameters": {"position": position},
    }


def _calibrated_with_components() -> CalibrationProfile:
    return CalibrationProfile(
        menu_open_wait_ms=900,
        inspector_refresh_wait_ms=700,
        source="human_reference",
        reference="logs/p0-human-reference/U01/demo.mkv",
        window_title="Unity",
        fields={
            "position": {"x": 520, "y": 210, "w": 420, "h": 26, "ocr": "vector"},
            "position.x": {"x": 560, "y": 210, "w": 90, "h": 26, "ocr": "scalar"},
            "position.y": {"x": 680, "y": 210, "w": 90, "h": 26, "ocr": "scalar"},
            "position.z": {"x": 800, "y": 210, "w": 90, "h": 26, "ocr": "scalar"},
        },
    )


def test_vector_input_clicks_each_component_before_typing() -> None:
    backend = _ClickableBackend()
    executor = GuiExecutor(backend=backend)

    result = executor.perform(
        "input_value", _transform_step([1.25, 2, -0.75]), calibration=_calibrated_with_components()
    )

    assert result["input"]["clicked"] is True
    fields = [item["field"] for item in result["input"]["typed"]]
    assert fields == ["position.x", "position.y", "position.z"]
    values = [item["value"] for item in result["input"]["typed"]]
    assert values == ["1.25", "2", "-0.75"]

    kinds = [name for name, _ in backend.calls if name != "wait"]
    assert kinds.count("click_field") == 3
    assert kinds.count("select_all") == 3
    assert kinds.count("press_enter") == 3
    # 每个分量都是"先点、再全选、再打"，顺序错了就会把值打进上一个框。
    first_click = kinds.index("click_field")
    assert kinds[first_click + 1] == "select_all"
    assert kinds[first_click + 2] == "input_value"
    typed = [payload for name, payload in backend.calls if name == "input_value"]
    assert typed[0] == ("position.x", "1.25")


def test_vector_input_refuses_when_component_regions_are_missing() -> None:
    backend = _ClickableBackend()
    executor = GuiExecutor(backend=backend)

    with pytest.raises(PlatformError) as excinfo:
        executor.perform("input_value", _transform_step([1, 2, 3]), calibration=_calibrated_with_fields())

    assert excinfo.value.code == "NOT_READY"
    assert excinfo.value.details[0]["code"] == "VECTOR_COMPONENT_NOT_CALIBRATED"
    # 一个键都没打：宁可不做，也不把数值打进不知道哪个框。
    assert [name for name, _ in backend.calls if name == "input_value"] == []


def test_scalar_input_without_click_capability_types_blind_and_says_so() -> None:
    backend = ScriptedBackend()
    executor = GuiExecutor(backend=backend)

    result = executor.perform("input_value", _rename_step(), calibration=_calibrated_with_fields())

    assert result["input"]["clicked"] is False
    assert result["input"]["typed"] == [{"field": "name", "value": "RecipeCube", "clicked": False}]


def test_vector_read_back_uses_component_regions_instead_of_one_wide_row() -> None:
    executor = GuiExecutor(backend=_RealLikeBackend(), recognizer=_FakeRecognizer("1.5"))

    result = executor.perform(
        "read_back", _transform_step([1.5, 1.5, 1.5]), calibration=_calibrated_with_components()
    )

    read_back = result["read_back"]
    # 三个分量各读一次：整行矩形在真实 Unity 上会把 Z 0 读成 Zio。
    assert len(read_back["regions"]) == 3
    assert read_back["normalised"] == [1.5, 1.5, 1.5]
    assert read_back["match"] is True
    assert read_back["channel"] == "screenshot+ocr"

def _with_menu(profile: CalibrationProfile) -> CalibrationProfile:
    """端到端用例要跑"GameObject>3D Object>Cube"和"File>Save"，给这两串菜单矩形。"""

    payload = profile.as_dict()
    fields = dict(payload.get("fields") or {})
    # create 步（menu_fields: game_object_menu / 3d_object_item / cube_item）
    fields["game_object_menu"] = {"x": 240, "y": 60, "w": 96, "h": 24, "ocr": "text"}
    fields["3d_object_item"] = {"x": 240, "y": 96, "w": 160, "h": 24, "ocr": "text"}
    fields["cube_item"] = {"x": 420, "y": 120, "w": 120, "h": 24, "ocr": "text"}
    # save 步（menu_fields: file_menu / save_item）
    fields["file_menu"] = {"x": 40, "y": 60, "w": 48, "h": 24, "ocr": "text"}
    fields["save_item"] = {"x": 40, "y": 92, "w": 140, "h": 24, "ocr": "text"}
    payload["fields"] = fields
    return CalibrationProfile.from_mapping(payload)


def _menu_profile(*, with_item: bool = True) -> CalibrationProfile:
    fields = {"file_menu": {"x": 40, "y": 60, "w": 48, "h": 24, "ocr": "text"}}
    if with_item:
        fields["save_item"] = {"x": 40, "y": 92, "w": 140, "h": 24, "ocr": "text"}
    return CalibrationProfile(
        menu_open_wait_ms=50,
        inspector_refresh_wait_ms=60,
        source="human_reference",
        reference="logs/p0-human-reference/U01/demo.mkv",
        window_title="Unity",
        fields=fields,
    )


def _save_step() -> dict:
    return {
        "step_id": "save",
        "action": "unity.scene.save",
        "parameters": {"scene_resource_id": "Assets/Scenes/SampleScene.unity"},
        "menu_fields": ["file_menu", "save_item"],
    }


def test_click_menu_clicks_each_calibrated_rect_in_order() -> None:
    backend = _ClickableBackend()
    executor = GuiExecutor(backend=backend, window_title="Unity")
    result = executor.perform("click_menu", _save_step(), calibration=_menu_profile())
    clicks = [call for call in backend.calls if call[0] == "click_field"]
    assert [region.x for _, region in clicks] == [40, 40]
    assert [region.y for _, region in clicks] == [60, 92]
    assert result["click_menu"]["fields"] == ["file_menu", "save_item"]


def test_click_menu_refuses_before_clicking_when_a_rect_is_missing() -> None:
    backend = _ClickableBackend()
    executor = GuiExecutor(backend=backend, window_title="Unity")
    with pytest.raises(PlatformError) as excinfo:
        executor.perform("click_menu", _save_step(), calibration=_menu_profile(with_item=False))
    details = excinfo.value.details or []
    assert details[0]["code"] == "FIELD_NOT_CALIBRATED"
    assert [call for call in backend.calls if call[0] == "click_field"] == []


# ---- 键鼠事件流（L1） ----------------------------------------------------


def _event_kinds(events: list[dict]) -> list[str]:
    return [event["kind"] for event in events]


def test_input_value_records_click_select_all_type_enter_in_order() -> None:
    """点中、全选、键入、回车四件事按真实顺序留痕，页面才有东西可读。"""

    executor = GuiExecutor(backend=_ClickableBackend())

    result = executor.perform("input_value", _rename_step(), calibration=_calibrated_with_fields())

    events = result["events"]
    assert _event_kinds(events) == ["click", "key", "type", "key"]
    click, select_all, typing, commit = events
    assert click["field"] == "name"
    assert click["region"] == {"x": 520, "y": 96, "w": 320, "h": 28, "ocr": "text"}
    assert select_all["keys"] == ["ctrl", "a"]
    assert select_all["purpose"] == "select_all"
    assert typing["field"] == "name"
    assert typing["text"] == "RecipeCube"
    assert commit["keys"] == ["enter"]
    assert commit["purpose"] == "commit"
    # t 是相对本步开始的秒数：单调不减，且保留 3 位小数。
    stamps = [event["t"] for event in events]
    assert stamps == sorted(stamps)
    assert all(isinstance(stamp, float) and round(stamp, 3) == stamp for stamp in stamps)


def test_blind_typing_records_no_click_event() -> None:
    """没点（脚本后端没有坐标能力）就不许凭空记一条 click。"""

    executor = GuiExecutor(backend=ScriptedBackend())

    result = executor.perform("input_value", _rename_step(), calibration=_calibrated_with_fields())

    assert _event_kinds(result["events"]) == ["type", "key"]


def test_click_menu_records_one_click_per_field() -> None:
    executor = GuiExecutor(backend=_ClickableBackend(), window_title="Unity")

    result = executor.perform("click_menu", _save_step(), calibration=_menu_profile())

    events = result["events"]
    assert _event_kinds(events) == ["click", "click"]
    assert [event["field"] for event in events] == ["file_menu", "save_item"]
    assert [event["region"]["y"] for event in events] == [60, 92]


def test_events_are_reset_at_the_start_of_each_perform() -> None:
    executor = GuiExecutor(backend=_ClickableBackend())
    profile = _calibrated_with_fields()

    first = executor.perform("input_value", _rename_step(), calibration=profile)
    second = executor.perform("input_value", _rename_step(), calibration=profile)

    assert len(first["events"]) == 4
    assert len(second["events"]) == 4
    assert executor.events == second["events"]
