"""多步骤编排：按模板逐步执行、每步对账、受预算约束，并保留干预与失败尝试。

设计要点：

- 只执行模板里已通过能力校验的动作；未授权动作在开始前整份拒绝。
- 每一步都必须有状态读回证据；回执只是补充，不是判据。
- 预算（步数／工具调用／重试／时间）可观测，触顶即暂停，不静默续跑。
- 模型给出的"成功描述"只作为记录，不参与验收判定。
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Protocol

from teaching_platform.core.errors import PlatformError
from teaching_platform.core.recovery import (
    APPLIED,
    NOT_APPLIED,
    RETRY_SAFE,
    RETRY_WITH_LOOKUP,
    UNKNOWN,
    build_intent,
    reconcile_action,
)
from teaching_platform.core.templates import (
    acceptance_passed,
    budget_of,
    check_action_availability,
    evaluate_acceptance,
    render_plan,
    template_actions,
)


class TemplateExecutor(Protocol):
    """编排器依赖的最小执行器接口（Unity 适配器与测试替身都实现它）。"""

    def apply(
        self,
        action: str,
        *,
        target_name: str | None,
        parameters: Mapping[str, Any],
        action_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        ...

    def read_state(self) -> dict[str, Any]:
        ...

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        ...


@dataclass
class BudgetTracker:
    max_steps: int
    max_tool_calls: int
    max_retries: int
    max_seconds: float
    steps_used: int = 0
    tool_calls: int = 0
    retries: int = 0
    started_at: float | None = None
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False)

    def __post_init__(self) -> None:
        # 起点必须与预算用同一个时钟，否则注入假时钟时 elapsed 会变成大负数。
        if self.started_at is None:
            self.started_at = self._clock()

    @classmethod
    def from_template(cls, template: Mapping[str, Any], *, clock: Callable[[], float] = time.monotonic) -> "BudgetTracker":
        budget = budget_of(template)
        return cls(
            max_steps=int(budget["max_steps"]),
            max_tool_calls=int(budget["max_tool_calls"]),
            max_retries=int(budget["max_retries"]),
            max_seconds=float(budget["max_seconds"]),
            _clock=clock,
        )

    def elapsed(self) -> float:
        return self._clock() - float(self.started_at or 0.0)

    def remaining_seconds(self) -> float:
        return max(self.max_seconds - self.elapsed(), 0.0)

    def check_step(self) -> str:
        """返回触顶原因；空串表示还能继续。"""

        if self.steps_used >= self.max_steps:
            return "steps"
        if self.elapsed() >= self.max_seconds:
            return "seconds"
        return ""

    def check_tool_call(self, count: int = 1) -> str:
        if self.tool_calls + count > self.max_tool_calls:
            return "tool_calls"
        if self.elapsed() >= self.max_seconds:
            return "seconds"
        return ""

    def spend_tool_call(self, count: int = 1) -> None:
        self.tool_calls += count

    def remaining_retries(self) -> int:
        return max(self.max_retries - self.retries, 0)

    def snapshot(self) -> dict[str, Any]:
        return {
            "max_steps": self.max_steps,
            "max_tool_calls": self.max_tool_calls,
            "max_retries": self.max_retries,
            "max_seconds": self.max_seconds,
            "steps_used": self.steps_used,
            "tool_calls": self.tool_calls,
            "retries": self.retries,
            "elapsed_seconds": round(self.elapsed(), 3),
            "token_budget": "unknown",
            "model_cost": "unknown",
        }


class Orchestrator:
    def __init__(
        self,
        executor: TemplateExecutor,
        *,
        store: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.executor = executor
        self.store = store
        self.clock = clock
        self.wall_clock = wall_clock
        self._epoch: Any = None
        # 执行器可以选择接受截止时间；不支持时仍按步边界判定预算。
        try:
            parameters = inspect.signature(executor.apply).parameters
        except (TypeError, ValueError):
            parameters = {}
        self._apply_takes_timeout = "timeout" in parameters
        self._captures = callable(getattr(executor, "capture", None))

    # ------------------------------------------------------------------ 记录
    def _record(self, run_id: str, stage: str, payload: Mapping[str, Any]) -> None:
        if self.store is not None:
            self.store.append(run_id, stage, dict(payload))

    # ------------------------------------------------------------------ 主流程
    def execute_template(
        self,
        template: Mapping[str, Any],
        *,
        run_id: str,
        available_actions: Iterable[str] | None = None,
        model_claim: str | None = None,
        start_state: Mapping[str, Any] | None = None,
        start_sequence: int = 0,
        teaching_requirement: Mapping[str, Any] | None = None,
        capture_frames: bool = False,
    ) -> dict[str, Any]:
        plan = render_plan(template)
        allowed = set(available_actions) if available_actions is not None else template_actions(template)
        check_action_availability(template, allowed)

        budget = BudgetTracker.from_template(template, clock=self.clock)
        report: dict[str, Any] = {
            "template_id": template.get("template_id"),
            "template_version": template.get("version"),
            "run_id": run_id,
            "status": "failed",
            "steps": [],
            "interventions": [],
            "failed_attempts": [],
            "budget": {},
            "acceptance": [],
            "model_claim": model_claim or "",
            "model_claim_used_for_verdict": False,
            "teaching_checks": [],
        }
        self._record(
            run_id,
            "template_loaded",
            {
                "template_id": template.get("template_id"),
                "template_version": template.get("version"),
                "app_family": template.get("app_family"),
                "steps": [step["step_id"] for step in plan],
            },
        )
        self._record(
            run_id,
            "run_meta",
            {
                "template_id": template.get("template_id"),
                "template_version": template.get("version"),
                "title": template.get("title"),
                "goal": template.get("goal"),
                "resources": template.get("resources") or {},
                "acceptance": [item.get("kind") for item in template.get("acceptance") or []],
                "budget": budget_of(template),
                "frame_capture": bool(capture_frames and self._captures),
            },
        )

        state = dict(start_state) if start_state is not None else self._read(run_id, budget, label="initial_state", action_id=run_id)
        if state.get("__budget_stop__"):
            return self._finish(report, budget, state=state, status="paused")

        sequence = int(start_sequence)
        # 首步若从 0 读全量历史，窗口会退化为无校验；这里先取一次基线。
        if sequence <= 0:
            baseline = self._collect(run_id, budget, after_sequence=0, action_id=run_id)
            if baseline.get("__budget_stop__"):
                return self._finish(report, budget, state=state, status="paused", reason=baseline["__budget_stop__"])
            self._record(
                run_id,
                "change_log_baseline",
                {key: baseline.get(key) for key in ("epoch", "first_sequence", "last_sequence", "count", "dropped")},
            )
            sequence = int(baseline.get("last_sequence") or 0)
            self._epoch = baseline.get("epoch")

        requirement = dict(teaching_requirement or {})
        if requirement:
            report["teaching_checks"].append(_teaching_check(requirement, template_actions(template), scope="preflight"))
            if not report["teaching_checks"][-1]["ok"]:
                report["interventions"].append(
                    {"kind": "teaching_violation", "step_id": "", "detail": report["teaching_checks"][-1]["detail"]}
                )
                return self._finish(report, budget, state=state, status="failed", reason="teaching_violation")

        done: dict[str, str] = {}
        for step in plan:
            if requirement:
                check = _teaching_check(requirement, {str(step["action"])}, scope="in_progress")
                check["step_id"] = step["step_id"]
                report["teaching_checks"].append(check)
                if not check["ok"]:
                    report["interventions"].append(
                        {"kind": "teaching_violation", "step_id": step["step_id"], "detail": check["detail"]}
                    )
                    return self._finish(report, budget, state=state, status="failed", reason="teaching_violation")
            stop = budget.check_step()
            if stop:
                report["interventions"].append({"kind": "budget_stop", "step_id": step["step_id"], "detail": stop})
                return self._finish(report, budget, state=state, status="paused", reason=stop)
            stop = budget.check_tool_call(self._step_cost(capture_frames))
            if stop:
                report["interventions"].append({"kind": "budget_stop", "step_id": step["step_id"], "detail": stop})
                return self._finish(report, budget, state=state, status="paused", reason=stop)

            dependencies = list(step.get("depends_on") or [])
            blocked = [name for name in dependencies if done.get(name) != APPLIED]
            if blocked:
                report["interventions"].append(
                    {"kind": "dependency_not_applied", "step_id": step["step_id"], "detail": ",".join(blocked)}
                )
                report["steps"].append(
                    {
                        "step_id": step["step_id"],
                        "action": step["action"],
                        "verdict": NOT_APPLIED,
                        "attempts": 0,
                        "depends_on": dependencies,
                        "dependencies_satisfied": False,
                    }
                )
                return self._finish(report, budget, state=state, status="failed", reason="dependency_not_applied")

            attempt = self._run_step(
                step,
                run_id=run_id,
                budget=budget,
                before_state=state,
                sequence=sequence,
                capture_frames=capture_frames,
            )
            record = attempt["record"]
            record["depends_on"] = dependencies
            record["dependencies_satisfied"] = all(done.get(name) == APPLIED for name in dependencies)
            done[step["step_id"]] = str(record["verdict"])
            report["steps"].append(record)
            sequence = attempt["sequence"]
            state = attempt["state"]
            if attempt.get("budget_stop"):
                report["interventions"].append({"kind": "budget_stop", "step_id": step["step_id"], "detail": attempt["budget_stop"]})
                return self._finish(report, budget, state=state, status="paused", reason=attempt["budget_stop"])
            if attempt["record"]["verdict"] != APPLIED:
                report["failed_attempts"].append(attempt["record"])
                report["interventions"].append(
                    {"kind": "step_stopped", "step_id": step["step_id"], "detail": attempt["record"]["verdict"]}
                )
                return self._finish(report, budget, state=state, status="failed", reason=attempt["record"]["verdict"])

        budget.steps_used = len(plan)
        results = evaluate_acceptance(template, state)
        report["acceptance"] = results
        status = "passed" if acceptance_passed(results) else "failed"
        if status == "failed":
            report["interventions"].append({"kind": "acceptance_failed", "step_id": "", "detail": "验收条件未满足"})
        return self._finish(report, budget, state=state, status=status)

    # ------------------------------------------------------------------ 单步
    def _run_step(
        self,
        step: Mapping[str, Any],
        *,
        run_id: str,
        budget: BudgetTracker,
        before_state: Mapping[str, Any],
        sequence: int,
        capture_frames: bool = False,
    ) -> dict[str, Any]:
        action = str(step["action"])
        target = step.get("target_name")
        parameters = dict(step.get("parameters") or {})
        action_id = f"{run_id}-{step['step_id']}"
        intent = build_intent(action, target_name=target, parameters=parameters, action_id=action_id)
        record: dict[str, Any] = {
            "step_id": step["step_id"],
            "action": action,
            "target_name": target,
            "action_id": action_id,
            "attempts": 0,
            "verdict": UNKNOWN,
            "decision": "inspect",
            "gaps": [],
            "matched": [],
        }

        attempts_allowed = 1 + budget.remaining_retries()
        attempt_no = 0
        state = dict(before_state)
        verdict = UNKNOWN
        decision = "inspect"
        gaps: list[str] = []
        matched: list[int] = []
        logged_gaps: list[str] = []
        while attempt_no < attempts_allowed:
            attempt_no += 1
            stop = budget.check_tool_call(self._step_cost(capture_frames))
            if stop:
                return {"record": record, "state": state, "sequence": sequence, "budget_stop": stop}
            if budget.remaining_seconds() <= 0:
                return {"record": record, "state": state, "sequence": sequence, "budget_stop": "seconds"}
            self._record(action_id, "request", intent)
            call_kwargs: dict[str, Any] = {
                "target_name": target,
                "parameters": parameters,
                "action_id": action_id,
            }
            if self._apply_takes_timeout:
                call_kwargs["timeout"] = budget.remaining_seconds()
            if capture_frames and self._captures:
                self._capture(action_id, budget, label="screenshot_before", suffix="before")
            try:
                receipt = self.executor.apply(action, **call_kwargs)
            except PlatformError as exc:
                # 派发阶段的断连/超时不能假设未生效：先记成结果不明，再用读回对账。
                receipt = {"success": False, "error": exc.code, "message": exc.message}
                self._record(action_id, "result_dispatch_failed", receipt)
            budget.spend_tool_call()
            self._record(action_id, "result", receipt)

            state = self._read(run_id, budget, label="state_after", action_id=action_id)
            if capture_frames and self._captures and not state.get("__budget_stop__"):
                self._capture(action_id, budget, label="screenshot_after", suffix="after")
            if state.get("__budget_stop__"):
                return {"record": record, "state": state, "sequence": sequence, "budget_stop": state["__budget_stop__"]}
            changes = self._collect(run_id, budget, after_sequence=sequence, action_id=action_id)
            if changes.get("__budget_stop__"):
                return {"record": record, "state": state, "sequence": sequence, "budget_stop": changes["__budget_stop__"]}
            noted = self._note_change_log(changes, previous=sequence, action_id=action_id)
            logged_gaps.extend(item for item in noted if item not in logged_gaps)
            sequence = int(changes.get("last_sequence") or sequence)
            self._record(action_id, "changes", changes)
            reconciliation = reconcile_action(
                intent=intent,
                before_state=before_state,
                after_state=state,
                changes=changes.get("entries") or [],
                receipt=receipt,
                observed_at_ms=int(self.wall_clock() * 1000),
            )
            self._record(action_id, "reconciliation", reconciliation)
            verdict = str(reconciliation["verdict"])
            decision = str(reconciliation["decision"])
            gaps = list(reconciliation["gaps"])
            matched = list(reconciliation["matching_change_sequences"])
            if verdict == APPLIED:
                break
            retryable = decision in {RETRY_SAFE, RETRY_WITH_LOOKUP} and budget.remaining_retries() > 0
            if not retryable:
                break
            budget.retries += 1
            record.setdefault("retry_reasons", []).append(decision)
            if decision == RETRY_WITH_LOOKUP:
                lookup = self._read(run_id, budget, label="retry_lookup", action_id=action_id)
                if lookup.get("__budget_stop__"):
                    return {"record": record, "state": state, "sequence": sequence, "budget_stop": lookup["__budget_stop__"]}
                self._record(action_id, "retry_lookup", {"objects": sorted((item.get("name") or "") for item in lookup.get("objects") or [])})

        record.update(
            {
                "attempts": attempt_no,
                "verdict": verdict,
                "decision": decision,
                "gaps": list(dict.fromkeys([*gaps, *logged_gaps])),
                "matched": matched,
            }
        )
        budget.steps_used += 1
        self._record(action_id, "step_summary", record)
        return {"record": record, "state": state, "sequence": sequence}

    # ------------------------------------------------------------------ 读取
    def _read(self, run_id: str, budget: BudgetTracker, *, label: str, action_id: str) -> dict[str, Any]:
        stop = budget.check_tool_call(1)
        if stop:
            return {"__budget_stop__": stop}
        state = self.executor.read_state()
        budget.spend_tool_call()
        self._record(action_id, label, state)
        return dict(state)

    def _step_cost(self, capture_frames: bool) -> int:
        """单步的工具调用预算：请求+读回+收集变更，截图各算一次。"""

        base = 3
        if capture_frames and self._captures:
            base += 2
        return base

    def _capture(self, action_id: str, budget: BudgetTracker, *, label: str, suffix: str) -> None:
        """截取动作前后的 Scene View；截图失败只记缺口，不改变动作判定。"""

        stop = budget.check_tool_call(1)
        if stop:
            self._record(action_id, label, {"error": f"budget:{stop}", "ref": ""})
            return
        name = f"{action_id}-{suffix}"
        try:
            payload = self.executor.capture(name)
        except PlatformError as exc:
            self._record(action_id, label, {"error": exc.code, "message": exc.message, "ref": ""})
            budget.spend_tool_call()
            return
        except Exception as exc:  # noqa: BLE001 - 截图失败不能中断动作链
            self._record(action_id, label, {"error": type(exc).__name__, "message": str(exc)[:200], "ref": ""})
            budget.spend_tool_call()
            return
        budget.spend_tool_call()
        self._record(action_id, label, dict(payload))

    def _note_change_log(self, changes: Mapping[str, Any], *, previous: int, action_id: str) -> list[str]:
        """把 epoch 跳变、序号缺口与丢弃记成显式缺口，而不是当成"没有变更"。"""

        gaps: list[str] = []
        epoch = changes.get("epoch")
        if self._epoch is None:
            self._epoch = epoch
        elif epoch is not None and epoch != self._epoch:
            gaps.append(f"collector_epoch_changed:{self._epoch}->{epoch}")
            self._epoch = epoch
        first = changes.get("first_sequence")
        if isinstance(first, int) and first > previous + 1:
            gaps.append(f"sequence_gap:{previous}->{first}")
        # dropped 是缓冲区累计淘汰数（跨轮次），不是本次窗口丢失；只留痕，不判缺口。
        if gaps:
            self._record(action_id, "change_log_gaps", {"gaps": gaps, "epoch": epoch, "first_sequence": first, "last_sequence": changes.get("last_sequence")})
        return gaps

    def _collect(self, run_id: str, budget: BudgetTracker, *, after_sequence: int, action_id: str) -> dict[str, Any]:
        stop = budget.check_tool_call(1)
        if stop:
            return {"__budget_stop__": stop}
        changes = self.executor.collect_changes(after_sequence)
        budget.spend_tool_call()
        return dict(changes)

    # ------------------------------------------------------------------ 收尾
    def _finish(
        self,
        report: dict[str, Any],
        budget: BudgetTracker,
        *,
        state: Mapping[str, Any],
        status: str,
        reason: str = "",
    ) -> dict[str, Any]:
        report["status"] = status
        report["budget"] = budget.snapshot()
        report["collector_epoch"] = self._epoch
        if reason:
            report["stopped_reason"] = reason
        if status != "passed":
            report["final_state_digest"] = _digest(state)
        self._record(str(report["run_id"]), "template_report", report)
        return report


def _teaching_check(requirement: Mapping[str, Any], actions: Iterable[str], *, scope: str) -> dict[str, Any]:
    """核对教学要求：动作必须落在允许集合内，且不得改用被禁止的替代做法。"""

    allowed = [str(item) for item in requirement.get("must_use") or []]
    forbidden = [str(item) for item in requirement.get("forbidden_alternatives") or []]

    def _matches(action: str, names: list[str]) -> bool:
        return any(action == name or action.endswith(f".{name}") or name in action for name in names)

    # must_use 是整份模板的约束，只能在整份计划上核对；单步只能核对禁用替代做法。
    missing = [] if scope != "preflight" else [action for action in actions if allowed and not _matches(action, allowed)]
    banned = [action for action in actions if _matches(action, forbidden)]
    problems = [f"动作不在教学要求内：{name}" for name in missing] + [f"使用了被禁止的替代做法：{name}" for name in banned]
    return {
        "scope": scope,
        "ok": not problems,
        "detail": "；".join(problems) if problems else "动作符合教学要求",
        "actions": sorted(actions),
        "requirement": {"must_use": allowed, "forbidden_alternatives": forbidden},
    }


def _digest(state: Mapping[str, Any]) -> dict[str, Any]:
    objects = [
        {"name": item.get("name"), "position": item.get("position"), "components": item.get("components")}
        for item in state.get("objects") or []
        if isinstance(item, Mapping)
    ]
    return {"object_count": len(objects), "is_dirty": state.get("is_dirty"), "objects": objects}


def available_actions_from_capabilities(capabilities: Iterable[Mapping[str, Any]]) -> set[str]:
    """只把 supported/experimental 且 native_write 的能力算作"当前可用动作"。"""

    actions: set[str] = set()
    for item in capabilities:
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("status") or "")
        if status not in {"supported", "experimental"}:
            continue
        if item.get("native_write") is False:
            continue
        action_id = item.get("action_id")
        if action_id:
            actions.add(str(action_id))
    return actions


def require_not_empty_plan(template: Mapping[str, Any]) -> None:
    if not template.get("steps"):
        raise PlatformError("INVALID_ARGUMENT", "任务模板没有步骤；未开始执行。")
