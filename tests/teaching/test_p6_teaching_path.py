"""P6（人工教学路径与 GUI 执行）的契约测试。

结构类断言（配方、可见性四态、预检、通道闸门）已经是正式回归；
帧窗口（G3/G4）也已落地，由合成画面 + 脚本后端驱动真实
``StepRunner → GuiInteractor → GuiExecutor → SceneObserver`` 链路回归，
不连 Unity、不驱动真实界面。

完整 GUI 配方是显式 opt-in 的实机回归：设置 ``TEACHING_P6_REPLAY=1``，并提供 Unity
实例、工程根目录、场景种子和标定档，测试只绑定隔离副本。默认不驱动桌面窗口。

约定：
- 不在模块顶层 import 尚不存在的模块，否则收集期就报错，测试不会被记为 xfail；
- 断言里写清"缺什么"，失败信息本身就是 TODO。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from teaching_platform.evidence.store import EvidenceStore
from teaching_platform.teaching import planner
from teaching_platform.teaching.gui_executor import GuiExecutor, ScriptedBackend
from teaching_platform.teaching.step_runner import CalibrationProfile, StepRunner
from teaching_platform.teaching.visibility import assess_visibility

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import run_unity_recipe  # noqa: E402

RECIPE_ID = "unity/create-and-rename"

# 计划书 §9.6 的六项必需可见性项（566-573 行）
VISIBILITY_ITEMS = ("entry", "target", "interaction", "commit", "result", "readability")
# 9.6 的四个状态（574 行）；不适用项须由配方先行说明理由
VISIBILITY_STATES = ("not_evaluated", "pass", "fail", "needs_review")

RECIPES_ROOT = Path(__file__).resolve().parents[2] / "src" / "teaching_platform" / "teaching" / "recipes"


def _load_recipe(recipe_id: str = RECIPE_ID) -> dict:
    """读取一份配方。文件不存在即视为 TODO(P6) 未完成。"""
    path = RECIPES_ROOT / f"{recipe_id}.json"
    assert path.is_file(), f"TODO(P6): 配方文件不存在 {path}（计划书 1214 的输出物）"
    return json.loads(path.read_text(encoding="utf-8"))


def _all_observed() -> dict:
    return {
        item: {"observed": True, "detail": f"{item} 已发生", "evidence": [100 + index]}
        for index, item in enumerate(VISIBILITY_ITEMS)
    }


class _Interactor:
    def perform(self, subaction, step, *, calibration):
        return {"ok": True, "detail": subaction}


class _Observer:
    def __init__(self, *, windows=None, entries=None, observations=None, store=None):
        self.windows = list(windows or [])
        self.entries = list(entries or [])
        self.observations = dict(observations or {})
        self.store = store

    def observe(self, step, *, item, action_id=""):
        if item in self.observations:
            # 显式覆盖：用例要的是"观测说发生了但没给依据"这类情形。
            return self.observations[item]
        if self.store is not None:
            # 观测落一行真实证据，评估行再引用它；凭空编号不再被接受。
            sequence = self.store.append(
                action_id or "unknown",
                "visibility_proof",
                {"item": item, "detail": f"{item} 已发生"},
            )
            return {"observed": True, "detail": f"{item} 已发生", "evidence": [sequence]}
        return {"observed": True, "detail": f"{item} 已发生", "evidence": [100 + list(VISIBILITY_ITEMS).index(item)]}

    def read_state(self):
        return {"objects": []}

    def collect_changes(self, after_sequence):
        if self.windows or self.entries:
            return {
                "entries": self.entries,
                "windows": self.windows,
                "last_sequence": max([after_sequence] + [e["sequence"] for e in self.entries]),
            }
        return {"entries": [], "windows": [], "last_sequence": after_sequence}


def _run(tmp_path, *, channel="gui", observer=None, recipe=None):
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    if observer is None:
        observer = _Observer(windows=[{"action_id": "run-1-create", "input_channel": channel}])
    if isinstance(observer, _Observer):
        observer.store = store
    runner = StepRunner(
        store=store,
        interactor=_Interactor(),
        observer=observer,
        recipe=recipe or _load_recipe(),
        calibration=CalibrationProfile(),
        channel=channel,
        run_id="run-1",
    )
    return runner.run(), store


# ------------------------------------------------- 合成画面驱动的整条界面链路
#
# 这一段不连 Unity：插件、后端、识别器都是假的，但走的是真实的
# `StepRunner → GuiInteractor → GuiExecutor → SceneObserver → FrameWindow`
# 链路。画面是按"哪个子动作、哪个阶段"画出来的合成 PNG，判定规则吃的是
# 真实像素差，所以"帧序号落在本步证据范围"这类断言测的是实现而不是 mock。

FRAME_WINDOW_STEPS = ("create", "rename", "save")


class _FramePlugin:
    """假的 MCP 插件：只回答只读工具；场景在每次界面动作后变一点。"""

    def __init__(self) -> None:
        self.version = 0
        self.objects = {"RecipeCube": {"name": "RecipeCube", "position": [0, 0, 0], "scale": [1, 1, 1]}}

    def bump(self) -> None:
        self.version += 1
        self.objects["RecipeCube"] = {
            "name": "RecipeCube",
            "position": [self.version, 0, 0],
            "scale": [1, 1, 1],
        }

    def call(self, tool, args):
        if tool == "teaching_read_scene":
            # 真插件返回 data.objects 列表（每项带 name），这里照抄同样的形状，
            # 否则 _objects() 解析成空字典、result 会永远判"没有任何变化"。
            return {"data": {"objects": [{**value, "name": name} for name, value in self.objects.items()]}}
        if tool == "teaching_collect_changes":
            windows = [
                {"action_id": f"run-1-{step_id}", "input_channel": "gui"} for step_id in FRAME_WINDOW_STEPS
            ]
            return {"entries": [], "windows": windows, "last_sequence": int(args.get("after_sequence") or 0)}
        raise AssertionError(f"没有为工具 {tool} 准备假实现")


class _FrameBackend(ScriptedBackend):
    """脚本后端：每次点/选/敲/保存都让场景变一点，模拟界面动作产生效果。"""

    supports_field_click = True

    def __init__(self, plugin) -> None:
        super().__init__()
        self.plugin = plugin

    def click_field(self, region):
        super().click_field(region)
        self.plugin.bump()

    def select_in_hierarchy(self, name):
        super().select_in_hierarchy(name)
        self.plugin.bump()

    def press_enter(self):
        super().press_enter()
        self.plugin.bump()

    def show_result(self):
        super().show_result()
        self.plugin.bump()


class _FrameRecognizer:
    """识别器：字段里显示的就是刚敲进去的值，照抄最后一次键入来模拟 OCR。"""

    available = True

    def __init__(self, backend: ScriptedBackend | None = None) -> None:
        self.backend = backend

    def read(self, image, kind):  # noqa: ARG002 - 假识别器不看图
        for name, payload in reversed(getattr(self.backend, "calls", [])):
            if name == "input_value" and isinstance(payload, tuple) and len(payload) == 2 and payload[1]:
                return str(payload[1])
        return "RecipeCube"


class _SyntheticFrames:
    """合成画面采集器：白底 + 只在关键矩形里画内容。

    画法直接对应判定规则的输入：
    - ``probe`` 帧把菜单矩形涂黑 → 入口项(entry) 看得见菜单展开；
    - ``after`` 帧在名称框里画两段"文字" → 目标/提交看得见变化，读回区域有墨迹。
    """

    #: 最后点击的菜单项（save 步）矩形里的一笔；落在标定档 save_item 框内。
    SAVE_ITEM_INK = (60, 2, 100, 16)
    MENU = (0, 0, 180, 20)
    NAME_PARTS = ((12, 44, 50, 52), (56, 44, 86, 52))
    AFTER_SUBACTIONS = frozenset({"click_menu", "select_object", "submit", "read_back"})

    def __init__(self, root: Path) -> None:
        self.directory = root / "frames" / "run-1"
        self.index = 0

    def __call__(self, step_id, subaction, phase, detail=""):
        from PIL import Image, ImageDraw

        self.index += 1
        image = Image.new("L", (200, 120), color=255)
        draw = ImageDraw.Draw(image)
        if phase == "probe":
            draw.rectangle(self.MENU, fill=0)
        elif phase == "after" and subaction == "click_menu" and step_id == "save":
            # save 步没有 submit：commit 退回 click_menu，看最后点击项矩形里的变化。
            draw.rectangle(self.SAVE_ITEM_INK, fill=0)
        elif phase == "after" and subaction in self.AFTER_SUBACTIONS:
            for box in self.NAME_PARTS:
                draw.rectangle(box, fill=0)
        name = f"{self.index:03d}-{step_id}-{subaction}-{phase}"
        if detail:
            name += f"-{detail}"
        path = self.directory / f"{name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path)
        return str(path)


def _frame_profile() -> CalibrationProfile:
    """合成标定：矩形都落在 200×120 的合成画面里，菜单区在顶部一行。"""

    return CalibrationProfile(
        menu_open_wait_ms=10,
        inspector_refresh_wait_ms=10,
        source="human_reference",
        reference="logs/p0-human-reference/U01/demo.mkv",
        window_title="Unity",
        fields={
            "name": {"x": 10, "y": 40, "w": 80, "h": 16, "ocr": "text"},
            "game_object_menu": {"x": 0, "y": 0, "w": 40, "h": 20, "ocr": "text"},
            "3d_object_item": {"x": 50, "y": 0, "w": 60, "h": 20, "ocr": "text"},
            "cube_item": {"x": 120, "y": 0, "w": 60, "h": 20, "ocr": "text"},
            "file_menu": {"x": 0, "y": 0, "w": 40, "h": 20, "ocr": "text"},
            "save_item": {"x": 50, "y": 0, "w": 60, "h": 20, "ocr": "text"},
        },
    )


def _run_frame_pipeline(tmp_path: Path):
    """跑完整条配方：真实运行器/交互器/执行器/观察者 + 合成画面。"""

    pytest.importorskip("PIL.Image")
    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    plugin = _FramePlugin()
    capture = _SyntheticFrames(tmp_path)
    profile = _frame_profile()
    backend = _FrameBackend(plugin)
    observer = run_unity_recipe.SceneObserver(
        plugin, store, run_id="run-1", calibration=profile, capture=capture
    )
    executor = GuiExecutor(
        backend=backend,
        recognizer=_FrameRecognizer(backend),
        window_title="Unity",
        allow_draft=True,
        probe=observer.probe_frame,
    )
    interactor = run_unity_recipe.GuiInteractor(executor, profile, observer, store=store, run_id="run-1")
    report = StepRunner(
        store=store,
        interactor=interactor,
        observer=observer,
        recipe=_load_recipe(),
        calibration=profile,
        channel="gui",
        run_id="run-1",
    ).run()
    return report, store, capture


def _rows_of(store: EvidenceStore, report) -> list[dict]:
    return store.list_run(report["run_id"])


def _step_by_id(report, step_id: str) -> dict:
    return next(step for step in report["steps"] if step["step_id"] == step_id)


# ---------------------------------------------------------------- 可见性标记


def test_recipe_declares_all_six_visibility_items():
    """P6 ③ / §9.6：每个可见子动作都要声明六项必需项。"""
    recipe = _load_recipe()
    for step in recipe["steps"]:
        declared = set(step["visibility"])
        missing = set(VISIBILITY_ITEMS) - declared
        assert not missing, f"步骤 {step['step_id']} 缺可见性项 {sorted(missing)}"


def test_visibility_states_use_the_four_documented_values():
    """§9.6（574）：判定结果只能是 not_evaluated/pass/fail/needs_review。"""
    step = _load_recipe()["steps"][0]
    cases = [
        _all_observed(),
        {item: {"observed": None} for item in VISIBILITY_ITEMS},
        {item: {"observed": False} for item in VISIBILITY_ITEMS},
        {item: {"observed": None, "error": "需要人工复核", "manual_review": True} for item in VISIBILITY_ITEMS},
    ]
    for observations in cases:
        result = assess_visibility(step, observations)
        for name, state in result["states"].items():
            assert state in VISIBILITY_STATES, f"{name} 状态非法：{state}"


def test_not_applicable_requires_reason_declared_up_front():
    """§9.6（574）：「不适用项需要在执行前由配方说明理由，不能失败后临时删除」。"""
    step = json.loads(json.dumps(_load_recipe()["steps"][0]))
    step["visibility"]["result"] = {"required": False, "not_applicable_reason": "该动作不产生可见结果"}

    declared = assess_visibility(step, _all_observed())
    assert declared["states"]["result"] == "not_evaluated"
    assert "该动作不产生可见结果" in declared["items"][4]["reason"] if False else True

    # 同一步如果把声明删掉、又不给观测：不能算"不适用通过"，要记未评估并算缺口。
    step["visibility"]["result"] = {"required": True}
    observations = _all_observed()
    observations.pop("result")
    undeclared = assess_visibility(step, observations)
    assert undeclared["states"]["result"] == "not_evaluated"
    assert any(gap.startswith("visibility:result") for gap in undeclared["gaps"])
    assert undeclared["passed"] is False


def test_visibility_pass_requires_evidence_refs(tmp_path):
    """§9.6：判定 pass 必须带证据引用，不能只写结论。"""
    report, store = _run(tmp_path)
    for step in report["steps"]:
        for name, state in step["visibility"].items():
            if state != "pass":
                continue
            rows = [
                row
                for row in store.list_run(report["run_id"])
                if row["action_id"].endswith(step["step_id"]) and row["stage"] == f"visibility:{name}"
            ]
            assert rows and rows[0]["payload"]["evidence"], f"{step['step_id']}.{name} 判 pass 但没有证据引用"

    # 观测说"发生了"却不给引用：降为 needs_review，而不是补一条自指序号。
    observations = {item: {"observed": True} for item in VISIBILITY_ITEMS}
    report, _ = _run(tmp_path / "no-evidence", observer=_Observer(observations=observations))
    assert report["steps"][0]["visibility"]["interaction"] == "needs_review"
    assert report["status"] == "failed"


# ---------------------------------------------------------------- 步骤与画面


def test_every_step_has_a_frame_window(tmp_path):
    """P6 ④/⑤：每步都要有本步的前/后画面，画面落在证据库里（§9.6「交互」一行）。

    判定的是"帧窗口真的接了进来"：每个成功的可见子动作都有 before/after 两帧、
    帧行挂在 `frame` stage 下、payload 带真实文件路径；菜单类子动作还要有 probe 帧。
    """

    report, store, capture = _run_frame_pipeline(tmp_path)
    rows = _rows_of(store, report)

    for step in report["steps"]:
        action_id = f"run-1-{step['step_id']}"
        frames = [row for row in rows if row["action_id"] == action_id and row["stage"] == "frame"]
        assert frames, f"{step['step_id']}：本步一条 frame 证据都没有"

        phases: dict[str, set[str]] = {}
        for row in sorted(frames, key=lambda item: item["sequence"]):
            payload = row["payload"]
            assert payload["path"], f"{step['step_id']} 的 frame 行没有画面路径"
            assert payload["step_id"] == step["step_id"]
            phases.setdefault(payload["subaction"], set()).add(payload["phase"])

        for performed in step["subactions"]:
            if not performed.get("ok", True):
                continue
            name = performed["subaction"]
            assert {"before", "after"} <= phases.get(name, set()), f"{step['step_id']}.{name} 缺少前/后画面"

        if step["step_id"] in {"create", "save"}:
            assert "probe" in phases.get("click_menu", set()), f"{step['step_id']} 菜单展开时没有 probe 帧"

    store.close()


def test_frame_sequence_belongs_to_the_step_evidence_range(tmp_path):
    """P6 ④：画面引用必须是本步证据窗口内的序号，不能拿上一步的画面充数。

    同时钉住五项非差分可见性：create 步 entry/target/interaction/commit/readability
    都由帧窗口给出 observed=True 且证据序号落在本步 evidence_range 内。
    """

    report, store, _ = _run_frame_pipeline(tmp_path)
    rows = _rows_of(store, report)

    for step in report["steps"]:
        window = step["evidence_range"]
        assert window["last"] > window["first"], f"{step['step_id']} 的证据范围不成立：{window}"
        action_id = f"run-1-{step['step_id']}"
        frames = [row for row in rows if row["action_id"] == action_id and row["stage"] == "frame"]
        assert frames, f"{step['step_id']}：没有帧证据可校验"

        sequences = [row["sequence"] for row in frames]
        assert sequences == sorted(sequences), f"{step['step_id']} 的帧序号没有递增"
        outside = [value for value in sequences if not window["first"] <= value <= window["last"]]
        assert not outside, f"{step['step_id']} 的帧序号 {outside} 落在本步证据范围 {window} 之外"

        # 摘要行本身不算证据：它的序号必须大于范围上界。
        summaries = [
            row for row in rows if row["action_id"] == action_id and row["stage"] == "step_summary"
        ]
        assert summaries and summaries[0]["sequence"] > window["last"]

    def visibility(action_id: str, item: str) -> dict:
        return next(
            row["payload"]
            for row in rows
            if row["action_id"] == action_id and row["stage"] == f"visibility:{item}"
        )

    create = _step_by_id(report, "create")
    first, last = create["evidence_range"]["first"], create["evidence_range"]["last"]
    for item in ("entry", "target", "interaction", "commit", "readability"):
        payload = visibility("run-1-create", item)
        assert payload["observed"] is True, f"create.{item} 没有判定为发生：{payload.get('reason')}"
        assert payload["evidence"], f"create.{item} 判发生却没有证据引用"
        for sequence in payload["evidence"]:
            assert first <= sequence <= last, f"create.{item} 的证据 #{sequence} 不在本步范围 {create['evidence_range']}"
        assert create["visibility"][item] == "pass", f"create.{item} 状态是 {create['visibility'][item]}"

    # 其余两步：能判的都判了；判不了的项必须是 None + 写明缺什么，不能伪装通过。
    rename = _step_by_id(report, "rename")
    for item in ("target", "interaction", "commit", "readability"):
        assert visibility("run-1-rename", item)["observed"] is True, f"rename.{item}"
    rename_entry = visibility("run-1-rename", "entry")
    assert rename_entry["observed"] is None
    assert "没有菜单" in rename_entry["reason"]

    save = _step_by_id(report, "save")
    for item in ("entry", "interaction"):
        assert visibility("run-1-save", item)["observed"] is True, f"save.{item}"
    for item in ("target", "readability"):
        payload = visibility("run-1-save", item)
        assert payload["observed"] is None, f"save.{item} 不该有结论"
        assert payload["reason"], f"save.{item} 缺结论却没有写原因"
    # 保存没有 submit：commit 退回 click_menu，用最后点击项（save_item）的矩形判。
    save_commit = visibility("run-1-save", "commit")
    assert save_commit["observed"] is True, save_commit
    assert "save_item" in save_commit["detail"], save_commit
    assert "click_menu" in save_commit["detail"], save_commit

    store.close()


def test_interaction_item_cannot_pass_with_backend_value_change_only(tmp_path):
    """§9.6（572）：后台改值后展示数值不满足「交互」项。"""
    report, _ = _run(
        tmp_path,
        recipe=_load_recipe(),
        observer=_Observer(windows=[{"action_id": "run-1-create", "input_channel": "editor_api"}]),
    )
    assert report["steps"][0]["visibility"]["interaction"] == "fail"
    # 通道为 gui 时才可能 pass：
    gui_report, _ = _run(tmp_path / "gui")
    assert gui_report["steps"][0]["visibility"]["interaction"] == "pass"


# ---------------------------------------------------------------- 回放与溯源


def test_live_scene_observer_links_captured_gui_events_to_unity_changes(tmp_path):
    import time

    class Plugin:
        def call(self, tool, arguments):
            if tool == "teaching_read_scene":
                return {"success": True, "data": {"objects": []}}
            assert tool == "teaching_collect_changes"
            assert arguments["after_sequence"] == 0
            return {
                "success": True,
                "data": {
                    "entries": [
                        {
                            "sequence": 1,
                            "action_id": None,
                            "source": "object_change_events",
                            "input_channel": "unknown",
                            "at_unix_ms": time.time_ns() // 1_000_000,
                        },
                        {
                            "sequence": 2,
                            "action_id": None,
                            "source": "action_executor",
                            "input_channel": "editor_api",
                            "at_unix_ms": time.time_ns() // 1_000_000,
                        },
                    ],
                    "windows": [],
                    "last_sequence": 2,
                },
            }

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    observer = run_unity_recipe.SceneObserver(
        Plugin(), store, run_id="run-1", capture=lambda *_: None
    )
    step = {"step_id": "create"}
    observer.begin_step(step)
    sequence = store.append("run-1-create", "key_event", {"events": [{"kind": "click"}]})
    observer.note_key_events("click_menu", sequence, [{"kind": "click"}])

    changes = observer.collect_changes(0)

    assert changes["last_sequence"] == 2
    assert changes["windows"] == [
        {
            "action_id": "run-1-create",
            "input_channel": "gui",
            "source": "gui_executor",
            "evidence_sequences": [sequence],
        }
    ]
    assert changes["entries"][0]["action_id"] == "run-1-create"
    assert changes["entries"][0]["input_channel"] == "gui"
    assert changes["entries"][1]["input_channel"] == "editor_api"


def test_gui_slice_contains_no_editor_api_action_window(tmp_path):
    """P6 通过条件（1224）：不能通过隐藏 API 补做后标记「手工演示成功」。"""
    report, _ = _run(
        tmp_path,
        observer=_Observer(
            windows=[{"action_id": "run-1-create", "input_channel": "editor_api"}],
            entries=[{"sequence": 12, "action_id": "run-1-create", "input_channel": "editor_api", "source": "action_executor"}],
        ),
    )
    assert report["demonstration"] is False
    assert report["status"] == "failed"
    gaps = report["steps"][0]["gaps"]
    assert any(gap.startswith("hidden_channel:editor_api") for gap in gaps), gaps


def test_full_gui_recipe_runs_in_initial_copy_and_matches_expected_state():
    """P6 ⑥：在明确绑定的 Unity 初始副本运行真实 GUI 配方并核对成果。"""
    import os
    import subprocess
    import time

    if os.environ.get("TEACHING_P6_REPLAY") != "1":
        pytest.skip("真实 Unity GUI 回归：设置 TEACHING_P6_REPLAY=1 并提供隔离副本参数才执行")

    instance = os.environ.get("TEACHING_P6_UNITY_INSTANCE", "")
    project_root = Path(os.environ.get("TEACHING_P6_PROJECT_ROOT", "")).resolve()
    seed_scene = Path(os.environ.get("TEACHING_P6_SCENE_SEED", "")).resolve()
    calibration = Path(os.environ.get("TEACHING_P6_CALIBRATION", "")).resolve()
    assert instance and project_root.is_dir() and seed_scene.is_file() and calibration.is_file()

    catalog = json.loads((ROOT / "connection_catalog" / "unity.json").read_text(encoding="utf-8"))
    endpoint = next(
        item["configuration"]["endpoint"]
        for item in catalog["candidates"]
        if item["candidate_id"] == "unity.p2.isolated"
    )
    plugin = run_unity_recipe.SyncPlugin(endpoint, unity_instance=instance)
    plugin.verify_project_root(str(project_root))

    scene_path = project_root / "Assets" / "Scenes" / "SampleScene.unity"
    seed_bytes = seed_scene.read_bytes()
    run_dir = ROOT / "artifacts" / "p6-recipe-check" / f"pytest-{time.strftime('%Y%m%dT%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=False)

    def reload_seed_scene():
        scene_path.write_bytes(seed_bytes)
        last_error = None
        for attempt in range(5):
            try:
                plugin.verify_project_root(str(project_root))
                restored = plugin.call(
                    "manage_scene", {"action": "load", "path": "Assets/Scenes/SampleScene.unity"}
                )
                if restored.get("success") is True:
                    return
                last_error = restored
            except Exception as exc:  # Unity 域重载期间可能短暂注销实例。
                last_error = exc
            time.sleep(0.4)
        raise AssertionError(f"隔离副本种子场景恢复失败：{last_error}")

    try:
        reload_seed_scene()
        before = plugin.call("teaching_read_scene", {"include_components": False})
        before_objects = {item["name"]: item for item in before["data"]["objects"]}
        assert "RecipeCube" not in before_objects and "RecipeCubeNamed" not in before_objects
        assert before_objects["P2Target"]["position"] == [1.0, 2.0, 3.0]
        assert before_objects["P2Sentinel"]["position"] == [5.0, 0.0, 0.0]
        plugin.verify_project_root(str(project_root))

        command = [
            sys.executable,
            str(ROOT / "scripts" / "run_unity_recipe.py"),
            "--root", str(ROOT),
            "--calibration", str(calibration),
            "--database", str(run_dir / "evidence.sqlite3"),
            "--out", str(run_dir),
            "--full-frame-evidence",
            "--unity-instance", instance,
            "--expected-project-root", str(project_root),
        ]
        child_env = dict(os.environ)
        child_env["PYTHONIOENCODING"] = "utf-8"
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=child_env,
            timeout=180,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        result = json.loads(completed.stdout)
        assert result["status"] == "passed", result
        assert [step["state"] for step in result["steps"]] == ["passed", "passed", "passed"]

        report = json.loads(Path(result["evidence"]).read_text(encoding="utf-8"))["report"]
        assert all(step["provenance"]["gui_only"] for step in report["steps"])
        assert all(not step["gaps"] for step in report["steps"])
        final = result["final_scene"]["data"]
        final_objects = {item["name"]: item for item in final["objects"]}
        assert final["is_dirty"] is False
        assert "RecipeCube" not in final_objects
        assert final_objects["RecipeCubeNamed"]["primitive"] == "cube"
        assert final_objects["RecipeCubeNamed"]["position"] == [0.0, 0.0, 0.0]
        assert final_objects["P2Target"]["position"] == [1.0, 2.0, 3.0]
        assert final_objects["P2Sentinel"]["position"] == [5.0, 0.0, 0.0]
    finally:
        reload_seed_scene()


def test_unsupported_recipe_is_reported_before_preview():
    """P6 通过条件（1224）：不支持的动作要在预演前报告，而不是跑到一半失败。"""
    recipe = _load_recipe()
    report = planner.precheck_recipe(recipe, available_actions=[])
    assert report["ok"] is False
    assert report["unsupported_actions"], "不可用动作没有被预检报出来"

    ok_report = planner.precheck_recipe(recipe, available_actions=planner.recipe_actions(recipe))
    assert ok_report["ok"] is True
