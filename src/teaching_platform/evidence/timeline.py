"""过程时间线：把动作证据整理成可追溯、可显示缺失的步骤视图。

设计约束（计划书 P5）：
- 时间线只呈现已记录的证据，不凭结果差异补造历史动作；
- 每个条目都能回到原始证据序号；
- 原始画面、状态回看、模型生成说明分别标注来源；
- 缺失的证据显式标出，而不是静默省略。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from .verifier import describe_screenshot

# stage -> (kind, 中文标签)
STAGE_META: dict[str, tuple[str, str]] = {
    "template_loaded": ("context", "模板载入"),
    "run_meta": ("context", "任务版本与资源"),
    "preflight": ("context", "环境预检"),
    "initial_state": ("state", "初始状态"),
    "change_log_baseline": ("changes", "变更日志基线"),
    "request": ("request", "动作请求"),
    "result": ("result", "实际结果"),
    "result_dispatch_failed": ("result", "派发未确认"),
    "retry_lookup": ("check", "重试前查证"),
    "state_after": ("state", "状态读回"),
    "pre_state": ("state", "动作前状态"),
    "post_state": ("state", "动作后状态"),
    "changes": ("changes", "变更事件"),
    "change_log_gaps": ("check", "日志缺口"),
    "reconciliation": ("check", "检查结论"),
    "step_request": ("request", "步骤请求"),
    "step_result": ("result", "步骤结果"),
    "step_summary": ("check", "步骤摘要"),
    "key_event": ("input", "键盘输入"),
    "frame": ("frame", "步骤画面"),
    "visibility_proof": ("evidence", "界面观测凭据"),
    "verification": ("check", "验收核对"),
    "screenshot_before": ("frame", "动作前画面"),
    "screenshot_after": ("frame", "动作后画面"),
    "screenshot_refs": ("frame", "画面引用"),
    "screenshot_files": ("frame", "画面文件校验"),
    "checkpoint_pre_action": ("checkpoint", "动作前检查点"),
    "checkpoint_milestone": ("checkpoint", "里程碑检查点"),
    "template_report": ("report", "运行结论"),
    "runner_report": ("report", "运行结论"),
    "runner_failure": ("report", "运行失败"),
    "recording_started": ("context", "录制已开始"),
    "recording_report": ("report", "录制与教程审核"),
    "recording_failure": ("report", "录制失败"),
    "subaction_timing": ("check", "子动作时间区间"),
}

SOURCE_LABELS = {
    "raw_frame": "原始画面",
    "state_readback": "状态回看",
    "model_generated": "模型生成说明",
    "recorded": "实际记录",
}

KIND_ORDER = ("context", "state", "changes", "request", "result", "frame", "check", "checkpoint", "report")


def _label(stage: str) -> tuple[str, str]:
    if stage in STAGE_META:
        return STAGE_META[stage]
    if stage.startswith("checkpoint_"):
        return ("checkpoint", "检查点")
    return ("check", stage)


def _source_for(kind: str) -> str:
    if kind == "frame":
        return "raw_frame"
    if kind == "state":
        return "state_readback"
    return "recorded"


def _resolve_frame(reference: str, roots: Sequence[str]) -> dict[str, Any]:
    """依次在已知工程根下解析画面引用；命中第一个存在文件即返回。"""

    checked: dict[str, Any] | None = None
    for root in roots:
        candidate = describe_screenshot(root, reference)
        if checked is None:
            checked = candidate
        if candidate.get("exists"):
            return candidate
    if checked is not None:
        return checked
    return describe_screenshot(".", reference)


def _roots_of(project_root: str | None, project_roots: Sequence[str] | None) -> list[str]:
    roots: list[str] = []
    if project_root:
        roots.append(str(project_root))
    for root in project_roots or ():
        if root and str(root) not in roots:
            roots.append(str(root))
    return roots


def _digest_frames(value: Any, *, project_roots: Sequence[str] = ()) -> list[dict[str, Any]]:
    """把画面引用整理成带校验信息的条目；文件缺失时保留引用并标 missing。"""

    if isinstance(value, str):
        candidates: list[Any] = [value]
    elif isinstance(value, Mapping):
        candidates = [value]
    elif isinstance(value, Sequence):
        candidates = list(value)
    else:
        return []

    roots = [root for root in project_roots if root]
    frames: list[dict[str, Any]] = []
    for item in candidates:
        if isinstance(item, str):
            info = _resolve_frame(item, roots)
            info["source"] = "raw_frame"
            info["missing"] = not info.get("exists")
            frames.append(info)
        elif isinstance(item, Mapping):
            entry = dict(item)
            entry["source"] = "raw_frame"
            reference = entry.get("ref") or entry.get("path") or ""
            if roots and reference and not entry.get("sha256"):
                checked = _resolve_frame(str(reference), roots)
                entry.update({key: checked[key] for key in ("exists", "size", "sha256", "path") if key in checked})
            entry.setdefault("missing", not bool(entry.get("exists")))
            entry.setdefault("ref", str(reference))
            frames.append(entry)
    return frames


def _missing_for(
    kinds: set[str],
    *,
    action: str | None,
    broken_frames: Sequence[int] = (),
) -> list[str]:
    """按动作类型列出缺失的证据，避免"什么都没显示"被当成没发生。

    broken_frames 收的是"画面条目存在但文件读不出来"的序号——只要有任意一帧
    坏了就算缺失，并把序号写出来；一张坏、一张好时不能因为多数帧正常就当作没问题。
    """

    missing: list[str] = []
    if "frame" not in kinds:
        missing.append("缺少对应画面")
    elif broken_frames:
        listed = "、".join(str(item) for item in broken_frames)
        missing.append(f"画面文件不可读取（序号 {listed}）")
    if "request" not in kinds:
        missing.append("缺少动作请求记录")
    if "result" not in kinds:
        missing.append("缺少实际结果记录")
    if "state" not in kinds:
        missing.append("缺少状态读回")
    if "check" not in kinds:
        missing.append("缺少检查结论")
    return missing


@dataclass
class TimelineEntry:
    sequence: int
    stage: str
    kind: str
    label: str
    source: str
    payload: Any
    frames: list[dict[str, Any]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "stage": self.stage,
            "kind": self.kind,
            "label": self.label,
            "source": self.source,
            "source_label": SOURCE_LABELS.get(self.source, self.source),
            "payload": self.payload,
            "frames": self.frames,
            "missing": self.missing,
        }


def build_timeline(
    records: Iterable[Sequence[Any]],
    *,
    run_id: str | None = None,
    project_root: str | None = None,
    project_roots: Sequence[str] | None = None,
    model_claims: Iterable[str] = (),
) -> dict[str, Any]:
    """records: ``(sequence, action_id, stage, payload)`` 序列，按证据表原始顺序传入。"""

    sections: list[dict[str, Any]] = []
    by_action: dict[str, dict[str, Any]] = {}
    for record in records:
        sequence, action_id, stage, payload = record[0], str(record[1] or ""), str(record[2] or ""), record[3]
        kind, label = _label(stage)
        entry = TimelineEntry(
            sequence=int(sequence),
            stage=stage,
            kind=kind,
            label=label,
            source=_source_for(kind),
            payload=payload,
            frames=_digest_frames(
                payload.get("ref") if isinstance(payload, Mapping) and kind == "frame" else (
                    payload if kind == "frame" else None
                ),
                project_roots=_roots_of(project_root, project_roots),
            ),
        )
        section = by_action.get(action_id)
        if section is None:
            section = {"action_id": action_id, "entries": [], "kinds": set(), "evidence_refs": []}
            by_action[action_id] = section
            sections.append(section)
        for frame in entry.frames:
            frame.setdefault("sequence", entry.sequence)
        section["entries"].append(entry)
        section["kinds"].add(kind)
        section["evidence_refs"].append(entry.sequence)

    for section in sections:
        is_run = bool(run_id) and section["action_id"] == run_id
        section["entries"] = [entry.as_dict() for entry in section["entries"]]
        section["kind"] = "run" if is_run else "step"
        section["title"] = _title_for(section, is_run=is_run)
        frames = [frame for entry in section["entries"] for frame in entry.get("frames") or []]
        section["missing"] = (
            []
            if is_run
            else _missing_for(
                section["kinds"],
                action=section["action_id"],
                broken_frames=[
                    int(frame.get("sequence") or 0)
                    for frame in frames
                    if frame.get("missing")
                ],
            )
        )
        if is_run and "report" not in section["kinds"]:
            section["missing"] = ["缺少运行结论记录"]
        section["first_sequence"] = section["evidence_refs"][0] if section["evidence_refs"] else None
        section["last_sequence"] = section["evidence_refs"][-1] if section["evidence_refs"] else None
        section["kinds"] = sorted(section["kinds"])
        section["step"] = _step_of(section["entries"])

    report = _report_of(sections)
    claims = [str(item) for item in model_claims if str(item).strip()]
    if not claims:
        claim = report.get("model_claim")
        if isinstance(claim, str) and claim.strip():
            claims = [claim.strip()]
    return {
        "run_id": run_id,
        "report": report,
        "task": _task_of(sections),
        "interventions": list(report.get("interventions") or []),
        "failed_attempts": [
            {
                "step_id": item.get("step_id"),
                "action": item.get("action"),
                "verdict": item.get("verdict"),
                "attempts": item.get("attempts"),
                "gaps": list(item.get("gaps") or []),
            }
            for item in report.get("failed_attempts") or []
        ],
        "retries": [
            {"step_id": item.get("step_id"), "attempts": item.get("attempts"), "reasons": list(item.get("retry_reasons") or [])}
            for section in sections
            for item in [section.get("step") or {}]
            if int(item.get("attempts") or 0) > 1
        ],
        "sections": sections,
        "counts": {
            "sections": len(sections),
            "entries": sum(len(section["entries"]) for section in sections),
            "frames": sum(len(entry.get("frames") or []) for section in sections for entry in section["entries"]),
        },
        "missing_evidence": sorted({item for section in sections for item in section["missing"]}),
        "model_claims": [
            {"text": text, "source": "model_generated", "source_label": SOURCE_LABELS["model_generated"]}
            for text in claims
        ],
        "notice": "时间线只呈现已记录证据；缺失项单独列出，不凭结果差异补造动作。",
    }


def _step_of(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把步骤摘要记录提到 section 上，便于前端显示重试与缺口。"""

    for entry in entries:
        if entry.get("stage") == "step_summary":
            payload = entry.get("payload")
            if isinstance(payload, Mapping):
                return dict(payload)
    return {}


def _report_of(sections: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """取运行结论记录；没有结论时返回空字典而不是猜。"""

    for section in sections:
        if section.get("kind") != "run":
            continue
        for entry in reversed(section.get("entries") or []):
            if entry.get("stage") in {"template_report", "runner_report", "runner_failure", "recording_report", "recording_failure"}:
                payload = entry.get("payload")
                if isinstance(payload, Mapping):
                    report = dict(payload)
                    if entry.get("stage") == "recording_report":
                        report["recipe_status"] = report.get("status")
                        report["status"] = report.get("teaching_status", "needs_review")
                    elif entry.get("stage") == "recording_failure":
                        report["status"] = "failed"
                    return report
    return {}


def _task_of(sections: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """任务版本与资源依赖来自 run_meta；缺它时明确为未知，不凭空补。"""

    for section in sections:
        for entry in section.get("entries") or []:
            if entry.get("stage") == "run_meta":
                payload = entry.get("payload")
                if isinstance(payload, Mapping):
                    return {
                        "template_id": payload.get("template_id"),
                        "template_version": payload.get("template_version"),
                        "title": payload.get("title"),
                        "resources": payload.get("resources") or {},
                        "acceptance": list(payload.get("acceptance") or []),
                        "budget": payload.get("budget") or {},
                    }
    return {}


def _object_map(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return {}
    objects = payload.get("objects")
    if isinstance(objects, Sequence) and not isinstance(objects, (str, bytes)):
        mapped: dict[str, dict[str, Any]] = {}
        for item in objects:
            if isinstance(item, Mapping) and item.get("name"):
                mapped[str(item["name"])] = dict(item)
        return mapped
    others = payload.get("others")
    if isinstance(others, Mapping):
        mapped = {}
        for name, position in others.items():
            mapped[str(name)] = {"name": str(name), "position": position}
        if payload.get("target_name"):
            mapped[str(payload["target_name"])] = {
                "name": str(payload["target_name"]),
                "position": payload.get("position"),
            }
        return mapped
    return {}


DIFF_FIELDS = ("position", "rotation_euler", "scale", "primitive", "components", "active")


def state_diff(before: Any, after: Any) -> dict[str, Any]:
    """对比两次状态读回；只报差异，并明确 before/after 各自的值。"""

    old = _object_map(before)
    new = _object_map(after)
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed: list[dict[str, Any]] = []
    for name in sorted(set(old) & set(new)):
        for key in DIFF_FIELDS:
            if key not in old[name] and key not in new[name]:
                continue
            if old[name].get(key) != new[name].get(key):
                changed.append(
                    {
                        "name": name,
                        "field": key,
                        "before": old[name].get(key),
                        "after": new[name].get(key),
                    }
                )
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "identical": not added and not removed and not changed,
    }


def _changes_of(diff: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """把增删改都摊平成可读的变化清单；创建型任务没有字段改动，也要答得出来。"""

    if not diff:
        return []
    changes: list[dict[str, Any]] = []
    for item in diff.get("added") or []:
        changes.append({"name": item, "field": "exists", "before": None, "after": "新增对象"})
    for item in diff.get("removed") or []:
        changes.append({"name": item, "field": "exists", "before": "存在", "after": None})
    for item in diff.get("changed") or []:
        changes.append(dict(item))
    return changes


def teacher_answers(timeline: Mapping[str, Any], *, diff: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """把"教师能否定位对象/参数/错误步骤"变成可回答的问题清单。"""

    sections = timeline.get("sections") or []
    failed = [section["action_id"] for section in sections if section.get("missing")]
    questions = [
        {
            "question": "这条记录改动了哪个对象？",
            "answer": sorted({ref for section in sections for ref in _targets(section)}),
            "evidence": [section["evidence_refs"][:2] for section in sections][:5],
        },
        {
            "question": "参数具体怎么变？",
            "answer": _changes_of(diff),
            "evidence": [section["evidence_refs"][:2] for section in sections][:5],
        },
        {
            "question": "哪一步是错的或证据不足？",
            "answer": failed or "无",
            "evidence": [section["missing"] for section in sections if section.get("missing")][:5],
        },
    ]
    return questions


def _targets(section: Mapping[str, Any]) -> list[str]:
    """收集这一段真正涉及的对象名；创建步骤的名字在 request.parameters.name 里。"""

    names: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value and value not in names:
            names.append(value)

    for entry in section.get("entries") or []:
        payload = entry.get("payload")
        if not isinstance(payload, Mapping):
            continue
        _add(payload.get("target_name"))
        _add(payload.get("name"))
        parameters = payload.get("parameters")
        if isinstance(parameters, Mapping):
            _add(parameters.get("name"))
    return names


def _title_for(section: Mapping[str, Any], *, is_run: bool) -> str:
    if is_run:
        return "运行上下文与结论"
    for entry in section.get("entries") or []:
        payload = entry.get("payload")
        if entry.get("stage") != "request" or not isinstance(payload, Mapping):
            continue
        action = payload.get("action") or ""
        target = payload.get("target_name") or ""
        detail = f"{action} → {target}" if target else str(action)
        return detail or section["action_id"]
    return str(section["action_id"])
