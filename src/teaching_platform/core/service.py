from __future__ import annotations

import hashlib
import copy
import os
import re
import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from .contracts import ContractRegistry, ContractValidationError
from .action_gate import ActionGate
from .errors import PlatformError
from .models import RequestHeader, ResponseEnvelope
from .capabilities import CapabilityRegistry
from .orchestrator import Orchestrator, available_actions_from_capabilities
from .templates import budget_of, check_action_availability, load_templates, template_actions
from .events import EventBatch, EventIngestor, EventIngestResult
from .scheduler import SchedulerBusy, SingleActionScheduler
from .store import FrameworkStore
from ..adapters.base import ExecutionContext
from ..adapters.registry import AdapterRegistry
from ..connectors.manager import ConnectionManager
from ..evidence.store import EvidenceStore
from ..connectors.unity_mcp import editor_settled_problems
from ..connectors.primary import simulation_primary_candidate


class FrameworkService:
    """HTTP 与 MCP 共用的本地核心服务；默认只运行合成适配器，真实软件按适配器接入。"""

    def __init__(
        self,
        registry: ContractRegistry,
        store: FrameworkStore,
        adapter: Any,
        action_gate: ActionGate | None = None,
        connection_manager: ConnectionManager | None = None,
        *,
        extra_adapters: list[Any] | None = None,
        software_probes: dict[str, Callable[[], dict[str, Any]]] | None = None,
        template_root: str | Path | None = None,
        template_executor_factory: Callable[[dict[str, Any]], Any] | None = None,
        template_actions: frozenset[str] | set[str] | None = None,
        recipe_root: str | Path | None = None,
        recipe_runner: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        evidence_store: Any | None = None,
        export_root: str | Path | None = None,
    ) -> None:
        self.registry = registry
        self.store = store
        self.adapter = adapter
        self.event_ingestor = EventIngestor(store)
        self.action_gate = action_gate or ActionGate()
        self._lock = threading.RLock()
        self.scheduler = SingleActionScheduler()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="teaching-segment")
        self._execution_contexts: dict[str, ExecutionContext] = {}
        self._uncertain_dispatch_failures: dict[tuple[str, str], dict[str, Any]] = {}
        self._closed = False
        self.adapters = AdapterRegistry()
        self.adapters.register(adapter.app_family, adapter)
        for extra in extra_adapters or []:
            self.adapters.register(extra.app_family, extra)
        self._software_probes: dict[str, Callable[[], dict[str, Any]]] = dict(software_probes or {})
        self._template_root = Path(template_root) if template_root is not None else Path(__file__).resolve().parents[3] / "templates" / "unity"
        self._template_executor_factory = template_executor_factory
        self._template_actions = frozenset(template_actions or ())
        self._recipe_root = Path(recipe_root) if recipe_root is not None else None
        self._recipe_runner = recipe_runner
        self.evidence = evidence_store
        self._export_root = Path(export_root) if export_root is not None else None
        self._readiness_generations: dict[str, int] = {}
        self._last_session_ids: dict[str, str | None] = {}
        registered = list(getattr(adapter, "capabilities", []))
        for extra in extra_adapters or []:
            registered.extend(getattr(extra, "capabilities", []))
        self.capabilities = CapabilityRegistry(registered)
        self.connections = connection_manager or ConnectionManager([simulation_primary_candidate()])
        self.store.recover_interrupted_work()
        restore_observation = getattr(self.adapter, "restore_completed_observation", None)
        if callable(restore_observation):
            for row in self.store.list_completed_adapter_observations():
                restore_observation(row["task_id"], row["payload"])

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for context in self._execution_contexts.values():
                context.cancelled.set()
        self._executor.shutdown(wait=True)
        self.store.close()

    def ingest_source_event(self, task_id: str, batch: EventBatch) -> EventIngestResult:
        return self.event_ingestor.ingest(task_id, batch)

    def call_tool(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if name not in self.registry.tool_names:
            raise ContractValidationError(f"未知工具：{name}")
        request_id = payload.get("request_id", "req-invalid") if isinstance(payload, dict) else "req-invalid"
        task_id = payload.get("task_id") if isinstance(payload, dict) else None
        try:
            self.registry.validate_tool_request(name, payload)
            RequestHeader.model_validate(
                {"contract_version": payload["contract_version"], "request_id": payload["request_id"]}
            )
            with self._lock:
                if self._closed:
                    raise PlatformError(
                        "NOT_READY",
                        "服务已关闭，不能接收新请求。",
                        side_effect_state="not_started",
                        retry_policy="after_fix",
                    )
                result = getattr(self, f"_tool_{name}")(payload)
            self.registry.validate_tool_response(name, result)
            return result
        except ContractValidationError as exc:
            result = self._error(
                request_id,
                task_id,
                None,
                "INVALID_ARGUMENT",
                str(exc),
                "not_started",
                "after_fix",
            )
        except PlatformError as exc:
            with self._lock:
                current = self.store.get_task(task_id) if isinstance(task_id, str) and not self._closed else None
            result = self._error(
                request_id,
                task_id,
                current["control_revision"] if current else None,
                exc.code,
                exc.message,
                exc.side_effect_state,
                exc.retry_policy,
                details=exc.details,
            )
        self.registry.validate_tool_response(name, result)
        return result

    def _tool_get_capabilities(self, payload: dict[str, Any]) -> dict[str, Any]:
        family = payload.get("app_family")
        if not isinstance(family, str) or family not in self._software_probes:
            return self._success(
                payload,
                None,
                None,
                "ok",
                {
                    "capability_revision": 1,
                    "connected": False,
                    "session_id": None,
                    "session_generation": None,
                    "capabilities": [],
                    "issues": [],
                },
            )
        readiness = self.software_readiness(family)
        return self._success(
            payload,
            None,
            None,
            "ok",
            {
                "capability_revision": readiness["capability_revision"],
                "connected": readiness["connected"],
                "session_id": readiness["session_id"],
                "session_generation": readiness["session_generation"],
                "capabilities": readiness["capabilities"],
                "issues": readiness["issues"],
            },
        )

    def has_software_probe(self, app_family: str) -> bool:
        """是否登记了真实软件只读探针；用于诊断与部署自检。"""
        return app_family in self._software_probes

    def software_readiness(self, app_family: str) -> dict[str, Any]:
        """向已登记的真实软件探针取只读能力结论；同一会话内重复调用不改变代数。"""
        probe = self._software_probes.get(app_family)
        if probe is None:
            raise PlatformError(
                "UNSUPPORTED_CAPABILITY",
                f"没有为 {app_family} 登记只读能力探针，无法核对真实软件状态。",
                side_effect_state="not_started",
                retry_policy="after_fix",
            )
        readiness = dict(probe())
        raw_session = readiness.get("session_id")
        session_key = raw_session if isinstance(raw_session, str) and raw_session else None
        with self._lock:
            generation = self._readiness_generations.get(app_family, 0)
            if generation == 0 or session_key != self._last_session_ids.get(app_family):
                generation += 1
                self._readiness_generations[app_family] = generation
                self._last_session_ids[app_family] = session_key
        readiness["session_id"] = _wire_session_id(session_key)
        readiness["session_generation"] = generation
        readiness["capability_revision"] = generation
        return readiness

    def _tool_list_templates(self, payload: dict[str, Any]) -> dict[str, Any]:
        family = payload.get("app_family")
        templates = [
            item
            for item in load_templates(self._template_root)
            if not isinstance(family, str) or item.get("app_family") == family
        ]
        listed = [
            {
                "template_id": str(item["template_id"]),
                "version": int(item["version"]),
                "title": str(item["title"]),
                "goal": str(item["goal"]),
                "step_count": len(item.get("steps") or []),
                "actions": sorted(template_actions(item)),
                "budget": budget_of(item),
            }
            for item in templates
        ]
        return self._success(payload, None, None, "ok", {"templates": listed, "total": len(listed)})

    def _tool_run_template(self, payload: dict[str, Any]) -> dict[str, Any]:
        template_id = payload["template_id"]
        templates = {str(item["template_id"]): item for item in load_templates(self._template_root)}
        template = templates.get(template_id)
        if template is None:
            raise PlatformError(
                "INVALID_ARGUMENT",
                f"未知任务模板：{template_id}；未开始执行。",
                details=[{"code": "TEMPLATE_NOT_FOUND", "field": "template_id", "message": template_id}],
            )

        available: set[str] = set(self._template_actions or ())
        issues: list[dict[str, Any]] = []
        readiness_probe: dict[str, Any] | None = None
        if not available and self.has_software_probe("unity"):
            readiness = self.software_readiness("unity")
            available = available_actions_from_capabilities(readiness["capabilities"])
        if self.has_software_probe("unity_write"):
            write_readiness = self.software_readiness("unity_write")
            issues = list(write_readiness.get("issues") or [])
            # 预检证据：连接错误重试过几次、最终是否仍为连接类失败；与动作失败分开留痕。
            readiness_probe = {
                "attempts": int(write_readiness.get("probe_attempts") or 1),
                "connection_error": bool(write_readiness.get("connection_error")),
                "connection_error_code": write_readiness.get("connection_error_code"),
            }
            editor = write_readiness.get("editor") or {}
            pending = editor_settled_problems(editor)
            if pending:
                raise PlatformError(
                    "NOT_READY",
                    f"Unity 编辑器尚未结算（{', '.join(pending)}）；未执行任何模板动作。",
                    details=[{"code": "UNITY_NOT_SETTLED", "field": "editor", "message": name} for name in pending],
                )
        # 非法动作在任何写入前整份拒绝：只暴露当前真实可用的动作。
        check_action_availability(template, available)

        factory = self._template_executor_factory
        if factory is None:
            raise PlatformError(
                "UNSUPPORTED_CAPABILITY",
                "未配置真实动作执行器，无法执行结构化任务；未开始执行。",
                details=[{"code": "TEMPLATE_EXECUTOR_MISSING", "field": "template", "message": template_id}],
            )
        executor = factory(template)
        run_id = str(payload.get("run_id") or self._new_id("run"))
        teaching = template.get("teaching") or {}
        requirement = {
            key: teaching[key]
            for key in ("must_use", "forbidden_alternatives")
            if teaching.get(key)
        }
        report = Orchestrator(executor, store=self.evidence).execute_template(
            template,
            run_id=run_id,
            available_actions=available,
            model_claim=payload.get("model_claim"),
            teaching_requirement=requirement or None,
            # 执行器支持截图时，每步都留下动作前后画面，供时间线回看（失败只记缺口）。
            capture_frames=callable(getattr(executor, "capture", None)),
        )
        # 只读探针的固定结论不是本次运行的阻塞项，单独留痕，避免与已应用的步骤同屏矛盾。
        report["issues"] = [item for item in issues if item.get("code") != "UNITY_WRITE_READ_ONLY_STAGE"]
        report["readiness_issues"] = issues
        if readiness_probe is not None:
            report["readiness_probe"] = readiness_probe
        return self._success(payload, None, None, "ok", report)

    def _tool_run_recipe(self, payload: dict[str, Any]) -> dict[str, Any]:
        from ..teaching.planner import find_recipe, recipe_dir

        recipe = find_recipe(
            payload["recipe_id"],
            directory=self._recipe_root or recipe_dir(),
        )
        if recipe is None:
            raise PlatformError(
                "INVALID_ARGUMENT",
                f"未知教学配方：{payload['recipe_id']}；未开始执行。",
                details=[{"code": "RECIPE_NOT_FOUND", "field": "recipe_id", "message": payload["recipe_id"]}],
            )
        if self._recipe_runner is None:
            raise PlatformError(
                "UNSUPPORTED_CAPABILITY",
                "未配置 GUI 配方执行器，未开始任何界面操作。",
                side_effect_state="not_started",
                retry_policy="after_fix",
                details=[{"code": "GUI_RECIPE_RUNNER_MISSING", "field": "recipe_id", "message": payload["recipe_id"]}],
            )

        run_id = str(payload.get("run_id") or self._new_id("run"))
        report = self._recipe_runner(recipe, run_id=run_id)
        return self._success(payload, None, None, "ok", report)

    def _tool_create_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        workflow = payload.get("workflow") or {"mode": "from_requirements"}
        workspace = workflow.get("workspace") or {}
        reference_project = workflow.get("reference_project") or {}
        self._check_reference_workspace_separation(
            workspace.get("project_path"), reference_project.get("project_path")
        )
        cached = self._begin_idempotency("create_case", "global", payload)
        if cached is not None:
            return cached
        task_id = self._new_id("task")
        task = {
            "task_id": task_id,
            "revision": 1,
            "control_revision": 1,
            "plan_revision": 0,
            "phase": "draft",
            "requirements": payload["requirements"],
            "source_resource_id": payload["source_resource_id"],
            "workflow": workflow,
            "plan": None,
        }
        self.store.create_task(task)
        self.store.append_event(
            task_id,
            "task_created",
            {
                "revision": 1,
                "phase": "draft",
                "source_resource_id": task["source_resource_id"],
                "requirements": task["requirements"],
                "workflow": task["workflow"],
                "workflow_mode": task["workflow"]["mode"],
            },
        )
        response = self._success(
            payload,
            task_id,
            1,
            "ok",
            {
                "task_revision": 1,
                "phase": "draft",
                "workflow_mode": task["workflow"]["mode"],
            },
        )
        self._complete_idempotency("create_case", "global", payload, response)
        return response

    def _tool_submit_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self._require_task(payload["task_id"])
        scope = payload["task_id"]
        cached = self._peek_idempotency("submit_plan", scope, payload)
        if cached is not None:
            return cached
        self._check_control_revision(task, payload["expected_control_revision"])
        if payload["task_revision"] != task["revision"]:
            raise PlatformError("PLAN_STALE", "任务修订已变化，需基于最新任务重新提交计划。")
        cached = self._begin_idempotency("submit_plan", scope, payload)
        if cached is not None:
            return cached

        plan = copy.deepcopy(payload["plan"])
        workflow_mode = (task.get("workflow") or {}).get("mode", "from_requirements")
        declared_workflow_mode = plan.get("workflow_mode")
        issues = self._validate_plan(plan)
        if declared_workflow_mode is not None and declared_workflow_mode != workflow_mode:
            issues.append(
                {
                    "code": "WORKFLOW_MODE_MISMATCH",
                    "field": "plan.workflow_mode",
                    "message": "计划入口模式必须与任务创建时选择的模式一致。",
                }
            )
        plan_revision = task["plan_revision"] + 1 if not issues else max(1, task["plan_revision"])
        if not issues:
            plan["workflow_mode"] = workflow_mode
            task["plan"] = plan
            task["plan_revision"] = plan_revision
            task["control_revision"] += 1
            task["phase"] = "ready"
            self.store.save_task(task)
            self.store.append_event(
                task["task_id"],
                "plan_frozen",
                {
                    "plan_revision": plan_revision,
                    "task_revision": task["revision"],
                    "workflow_mode": workflow_mode,
                },
            )
        response = self._success(
            payload,
            task["task_id"],
            task["control_revision"],
            "ok",
            {"plan_revision": plan_revision, "validation": "invalid" if issues else "valid", "issues": issues},
        )
        self._complete_idempotency("submit_plan", scope, payload, response)
        return response

    def _tool_run_segment(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self._require_task(payload["task_id"])
        scope = payload["task_id"]
        uncertain = self._uncertain_dispatch_failures.get((scope, payload["idempotency_key"]))
        if uncertain is not None:
            return uncertain
        cached = self._peek_idempotency("run_segment", scope, payload)
        if cached is not None:
            return cached
        if any(job["job_state"] == "reconciling" for job in self.store.list_jobs_for_task(task["task_id"])):
            raise PlatformError(
                "PRECONDITION_FAILED",
                "任务存在结果未知的作业，需先完成对账再发起新的执行。",
                side_effect_state="unknown",
                retry_policy="reconcile_first",
            )
        self._check_control_revision(task, payload["expected_control_revision"])
        if task["plan"] is None or payload["plan_revision"] != task["plan_revision"]:
            raise PlatformError("PLAN_STALE", "没有与当前任务版本匹配的已冻结计划。")
        segment = next(
            (item for item in task["plan"]["segments"] if item["segment_id"] == payload["segment_id"]), None
        )
        if segment is None:
            raise PlatformError("INVALID_ARGUMENT", "计划中不存在指定片段。")
        selected_steps = self._ordered_segment_steps(task["plan"], segment)
        self._check_step_dependencies(task, selected_steps)
        adapter = self._adapter_for_steps(selected_steps)
        self._check_task_workspace_context(task, adapter)
        if any(not adapter.supports_recipe(step["recipe_id"]) for step in selected_steps):
            raise PlatformError(
                "UNSUPPORTED_CAPABILITY",
                f"{adapter.app_family} 适配器不支持该配方；未执行后台补做。",
                side_effect_state="not_started",
                retry_policy="after_fix",
            )
        self.action_gate.authorize(adapter, task["task_id"], selected_steps)
        adapter.validate_steps(task["task_id"], selected_steps)
        cached = self._begin_idempotency("run_segment", scope, payload)
        if cached is not None:
            return cached

        workflow_mode = task["plan"].get("workflow_mode") or (task.get("workflow") or {}).get(
            "mode", "from_requirements"
        )
        job_id = self._new_id("job")
        run_id = self._new_id("run")
        attempt_id = self._new_id("attempt")
        job = {
            "job_id": job_id,
            "task_id": task["task_id"],
            "job_state": "queued",
            "phase": "producing",
            "stage_state": "running",
            "plan_revision": task["plan_revision"],
            "workflow_mode": workflow_mode,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "progress": 0.0,
            "blocked_reason": None,
            "next_action": "poll",
            "attempt_state": "prepared",
            "artifacts": [],
            "reports": [],
        }
        response = self._success(
            payload,
            task["task_id"],
            task["control_revision"],
            "accepted",
            {"job_id": job_id},
        )
        try:
            self.store.persist_queued_job(
                job,
                {"job_id": job_id, "segment_id": payload["segment_id"], "attempt_state": "prepared"},
                "run_segment:" + scope,
                payload["idempotency_key"],
                response,
            )
        except sqlite3.Error:
            response = self._error(
                payload["request_id"],
                task["task_id"],
                task["control_revision"],
                "NOT_READY",
                "执行意图未能持久化，任务没有派发；修复存储后使用新的幂等键重试。",
                "not_started",
                "after_fix",
            )
            self._complete_idempotency("run_segment", scope, payload, response)
            return response
        context = ExecutionContext()
        self._execution_contexts[job_id] = context
        try:
            self._executor.submit(
                self._execute_segment,
                task["task_id"],
                payload["segment_id"],
                selected_steps,
                job_id,
                context,
                adapter,
            )
        except Exception:
            context.dispatch_rejected = True
            context.cancelled.set()
            self._execution_contexts.pop(job_id, None)
            response = self._error(
                payload["request_id"],
                task["task_id"],
                task["control_revision"],
                "NOT_READY",
                "后台执行器未能接收任务；作业已取消且没有派发，修复执行器后使用新的幂等键重试。",
                "not_started",
                "after_fix",
            )
            job.update(
                job_state="cancelled",
                stage_state="idle",
                attempt_state="cancelled",
                progress=0.0,
                blocked_reason=None,
                next_action="none",
            )
            try:
                self.store.cancel_queued_job(job, "run_segment:" + scope, payload["idempotency_key"], response)
            except Exception:
                response = self._error(
                    payload["request_id"],
                    task["task_id"],
                    task["control_revision"],
                    "TIMEOUT_UNKNOWN",
                    "执行器拒绝任务，但取消状态未能持久化；作业需先对账，不能重发。",
                    "unknown",
                    "reconcile_first",
                )
                self._uncertain_dispatch_failures[(scope, payload["idempotency_key"])] = response
            return response
        return response

    def _adapter_for_steps(self, steps: list[dict[str, Any]]) -> Any:
        """按动作前缀把片段路由到对应软件的适配器；只读或状态不明的适配器在这里拒绝写入。"""
        if not steps:
            return self.adapter
        families = {
            _ACTION_ADAPTER_FAMILIES.get(
                str(step["operation"]["action"]).split(".", 1)[0],
                str(step["operation"]["action"]).split(".", 1)[0],
            )
            for step in steps
        }
        if len(families) > 1:
            raise PlatformError(
                "UNSUPPORTED_CAPABILITY",
                "一个片段混用了多个软件的步骤，未执行；请按软件拆分为独立片段。",
                side_effect_state="not_started",
                retry_policy="after_fix",
            )
        family = families.pop()
        adapter = self.adapters.get(family)
        if adapter is None:
            if getattr(self.adapter, "simulation_only", False):
                # 合成阶段：未接入真实软件的家族仍由模拟适配器处理，结论一律标记为合成。
                return self.adapter
            raise PlatformError(
                "AUTH_REQUIRED",
                f"没有为 {family} 注册可用适配器，默认适配器也未获合成授权；未执行。",
                side_effect_state="not_started",
                retry_policy="after_fix",
            )
        if getattr(adapter, "write_enabled", True) is False:
            refusal = getattr(adapter, "write_refusal", None)
            if callable(refusal):
                raise refusal()
            raise PlatformError(
                "SCOPE_DENIED",
                f"{family} 适配器处于只读接入阶段，拒绝写入；未执行。",
                side_effect_state="not_started",
                retry_policy="after_fix",
            )
        return adapter

    def _execute_segment(
        self,
        task_id: str,
        segment_id: str,
        selected_steps: list[dict[str, Any]],
        job_id: str,
        context: ExecutionContext,
        adapter: Any | None = None,
    ) -> None:
        adapter = adapter or self.adapter
        try:
            with self._lock:
                job = self.store.get_job(job_id)
                if job is None or job["job_state"] in {"cancelled", "completed", "failed", "reconciling"}:
                    return
                if context.dispatch_rejected:
                    return
                if context.cancelled.is_set() or job["job_state"] == "stop_requested":
                    self._finish_cancelled_job(job, "absent")
                    return
                if job["job_state"] != "queued":
                    return
                current_task = self._require_task(task_id)
                blocked_reason = None
                if current_task["plan_revision"] != job["plan_revision"]:
                    blocked_reason = "plan_stale"
                elif any(
                    other["job_id"] != job_id and other["job_state"] == "reconciling"
                    for other in self.store.list_jobs_for_task(task_id)
                ):
                    blocked_reason = "prior_result_unknown"
                else:
                    try:
                        self._check_task_workspace_context(current_task, adapter)
                    except PlatformError:
                        blocked_reason = "workspace_binding_changed"
                if blocked_reason:
                    job.update(
                        job_state="failed", stage_state="blocked", attempt_state="failed", progress=None,
                        blocked_reason=blocked_reason,
                        side_effect_state="absent",
                        next_action="reconcile" if blocked_reason == "prior_result_unknown" else "user_review",
                    )
                    job["event_cursor"] = self.store.append_event(
                        task_id, "segment_execution_blocked",
                        {"job_id": job_id, "side_effect_state": "absent", "reason": blocked_reason},
                        job_id,
                    )
                    self.store.save_job(job)
                    return
                job.update(job_state="running", attempt_state="dispatched")
                self.store.save_job(job)
                self.store.append_event(
                    task_id,
                    "segment_dispatched",
                    {"job_id": job_id, "segment_id": segment_id, "attempt_state": "dispatched"},
                    job_id,
                )

            try:
                with self.scheduler.claim(job_id):
                    receipt = adapter.execute(task_id, segment_id, {"steps": selected_steps}, context)
            except SchedulerBusy as exc:
                receipt = {"state": "failed", "side_effect_state": "absent", "message": str(exc)}
            except Exception as exc:
                receipt = {
                    "state": "unknown",
                    "side_effect_state": "unknown",
                    "message": f"适配器调用中断：{type(exc).__name__}",
                }
            receipt = self._normalize_execution_receipt(receipt)
            with self._lock:
                job = self.store.get_job(job_id)
                if job is None:
                    return
                if receipt["state"] == "unknown":
                    job.update(
                        job_state="reconciling",
                        stage_state="blocked",
                        attempt_state="unknown",
                        progress=None,
                        blocked_reason="write_result_unknown",
                        next_action="reconcile",
                    )
                    job["reports"] = self._build_run_reports(job, "unknown")
                    cursor = self.store.append_event(
                        task_id,
                        "write_result_unknown",
                        {
                            "job_id": job_id,
                            "attempt_state": "unknown",
                            "side_effect_state": receipt["side_effect_state"],
                            "retry_count": 0,
                        },
                        job_id,
                    )
                elif receipt["state"] == "cancelled":
                    job.update(
                        job_state="cancelled",
                        stage_state="idle",
                        attempt_state="cancelled",
                        progress=0.0,
                        blocked_reason=None,
                        next_action="none",
                    )
                    cursor = self.store.append_event(
                        task_id,
                        "segment_cancelled",
                        {"job_id": job_id, "attempt_state": "cancelled", "side_effect_state": "absent"},
                        job_id,
                    )
                elif receipt["state"] == "failed":
                    job.update(
                        job_state="failed",
                        stage_state="idle",
                        attempt_state="failed",
                        progress=None,
                        blocked_reason="execution_failed",
                        side_effect_state=receipt["side_effect_state"],
                        next_action="user_review",
                    )
                    job["reports"] = self._build_run_reports(job, "needs_review")
                    cursor = self.store.append_event(
                        task_id,
                        "simulation_segment_failed",
                        {
                            "job_id": job_id,
                            "attempt_state": "failed",
                            "side_effect_state": receipt["side_effect_state"],
                        },
                        job_id,
                    )
                else:
                    evidence_refs = self._record_adapter_observations(task_id, job, receipt.get("observations", []))
                    job["completed_step_ids"] = sorted({
                        event["step_id"] for event in receipt.get("observations", [])
                        if event["phase"] == "verification" and event["data"].get("state") == "pass"
                    })
                    job.update(
                        job_state="completed",
                        stage_state="idle",
                        attempt_state="succeeded",
                        progress=1.0,
                        blocked_reason=None,
                        next_action="none",
                    )
                    job["reports"] = self._build_run_reports(job, "needs_review")
                    for report in job["reports"]:
                        report["evidence_refs"] = evidence_refs[-200:]
                    cursor = self.store.append_event(
                        task_id,
                        "simulation_segment_completed",
                        {"job_id": job_id, "attempt_state": "succeeded", "simulation_only": True},
                        job_id,
                    )
                job["event_cursor"] = cursor
                self.store.save_job(job)
        except Exception as exc:
            self._reconcile_worker_failure(task_id, job_id, exc)
        finally:
            with self._lock:
                self._execution_contexts.pop(job_id, None)

    def _reconcile_worker_failure(
        self,
        task_id: str,
        job_id: str,
        error: Exception,
    ) -> None:
        try:
            with self._lock:
                job = self.store.get_job(job_id)
                if job is None or job["job_state"] in {"cancelled", "completed", "failed", "reconciling"}:
                    return
                job.update(
                    job_state="reconciling",
                    stage_state="blocked",
                    attempt_state="unknown",
                    progress=None,
                    blocked_reason="worker_state_unknown",
                    next_action="reconcile",
                )
                job["reports"] = self._build_run_reports(job, "unknown")
                cursor = self.store.append_event(
                    task_id,
                    "write_result_unknown",
                    {
                        "job_id": job_id,
                        "attempt_state": "unknown",
                        "side_effect_state": "unknown",
                        "worker_error": type(error).__name__,
                        "retry_count": 0,
                    },
                    job_id,
                )
                job["event_cursor"] = cursor
                self.store.save_job(job)
        except Exception:
            return

    @staticmethod
    def _normalize_execution_receipt(receipt: Any) -> dict[str, Any]:
        if not isinstance(receipt, dict):
            return {"state": "unknown", "side_effect_state": "unknown"}
        state = receipt.get("state")
        side_effect_state = receipt.get("side_effect_state")
        message = receipt.get("message")
        if not isinstance(state, str) or not isinstance(side_effect_state, str):
            return {"state": "unknown", "side_effect_state": "unknown", "message": message}
        if state == "unknown":
            return {"state": "unknown", "side_effect_state": "unknown", "message": message}
        if state == "succeeded" and side_effect_state == "present":
            return {**receipt, "state": "succeeded", "side_effect_state": "present"}
        if state == "failed" and side_effect_state in {"not_started", "absent"}:
            return {**receipt, "state": "failed", "side_effect_state": "absent"}
        if state == "cancelled" and side_effect_state in {"not_started", "absent"}:
            return {**receipt, "state": "cancelled", "side_effect_state": "absent"}
        return {"state": "unknown", "side_effect_state": "unknown", "message": message}

    def _finish_cancelled_job(self, job: dict[str, Any], side_effect_state: str) -> None:
        job.update(
            job_state="cancelled",
            stage_state="idle",
            attempt_state="cancelled",
            progress=0.0,
            blocked_reason=None,
            next_action="none",
        )
        cursor = self.store.append_event(
            job["task_id"],
            "segment_cancelled",
            {"job_id": job["job_id"], "attempt_state": "cancelled", "side_effect_state": side_effect_state},
            job["job_id"],
        )
        job["event_cursor"] = cursor
        self.store.save_job(job)

    def _build_run_reports(self, job: dict[str, Any], state: str) -> list[dict[str, Any]]:
        if state == "unknown":
            code = "WRITE_RESULT_UNKNOWN"
            message = "执行结果未知，需先核对软件状态后再评估。"
        else:
            code = "SYNTHETIC_ONLY"
            message = "当前结果来自合成适配器，不能证明真实软件操作或教学效果。"
        return [
            {
                "report_id": self._new_id("report"),
                "category": category,
                "rule_revision": 1,
                "plan_revision": job["plan_revision"],
                "run_id": job["run_id"],
                "attempt_id": job["attempt_id"],
                "state": state,
                "issues": [{"code": code, "field": "run_id", "message": message}],
                "evidence_refs": [],
            }
            for category in ("engineering", "method", "visibility")
        ]

    def _record_adapter_observations(
        self, task_id: str, job: dict[str, Any], observations: list[dict[str, Any]]
    ) -> list[str]:
        evidence_refs: list[str] = []
        step_refs: dict[str, list[str]] = {}
        action_ids: dict[str, str] = {}
        for observation in observations:
            payload = copy.deepcopy(observation)
            step_id = payload["step_id"]
            action_ids.setdefault(step_id, self._new_id("action"))
            payload.update(
                job_id=job["job_id"], run_id=job["run_id"], attempt_id=job["attempt_id"],
                workflow_mode=job.get("workflow_mode", "from_requirements"),
                action_id=action_ids[step_id], received_at_ms=time.time_ns() // 1_000_000,
            )
            if payload["phase"] == "teaching":
                for step in payload["data"]["steps"]:
                    step["evidence_refs"] = list(step_refs.get(step_id, []))
            cursor = self.store.append_event(task_id, "adapter_observation", payload, job["job_id"])
            event = self.store.read_events(task_id, after_sequence=int(cursor) - 1, limit=1)[0]
            evidence_refs.append(event["event_id"])
            step_refs.setdefault(step_id, []).append(event["event_id"])
        return evidence_refs

    def _tool_get_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.get_job(payload["job_id"])
        if job is None:
            raise PlatformError("TARGET_MISSING", "未找到该作业。")
        task = self._require_task(job["task_id"])
        data = {
            "job_id": job["job_id"],
            "job_state": job["job_state"],
            "phase": job["phase"],
            "stage_state": job["stage_state"],
            "plan_revision": job["plan_revision"],
            "workflow_mode": job.get("workflow_mode") or (task.get("workflow") or {}).get(
                "mode", "from_requirements"
            ),
            "run_id": job["run_id"],
            "progress": job["progress"],
            "blocked_reason": job["blocked_reason"],
            "next_action": job["next_action"],
            "event_cursor": job.get("event_cursor"),
            "artifacts": job["artifacts"],
            "reports": job["reports"],
        }
        return self._success(payload, task["task_id"], task["control_revision"], "ok", data)

    def _tool_get_evidence(self, payload: dict[str, Any]) -> dict[str, Any]:
        task_id = payload["task_id"]
        task = self._require_task(task_id)
        earliest_sequence = self.store.event_recovery_floor(task_id)
        after_sequence = earliest_sequence - 1
        cursor = payload.get("cursor")
        if cursor:
            prefix, separator, value = cursor.rpartition(":")
            if not separator:
                raise PlatformError("INVALID_ARGUMENT", "证据游标格式无效。")
            if prefix != task_id:
                raise PlatformError("SCOPE_DENIED", "证据游标不属于当前任务。")
            try:
                after_sequence = int(value)
            except ValueError as exc:
                raise PlatformError("INVALID_ARGUMENT", "证据游标格式无效。") from exc
            if after_sequence < 0:
                raise PlatformError("INVALID_ARGUMENT", "证据游标超出当前任务的可用范围。")
            if after_sequence < earliest_sequence - 1:
                recovery_cursor = f"{task_id}:{earliest_sequence - 1}"
                raise PlatformError(
                    "CURSOR_EXPIRED",
                    "证据游标早于当前恢复基线，请从建议游标继续读取。",
                    retry_policy="read_retry",
                    details=[{
                        "code": "CURSOR_RESET_REQUIRED",
                        "field": "cursor",
                        "message": f"恢复游标：{recovery_cursor}",
                    }],
                )
            if after_sequence > self.store.latest_event_sequence(task_id):
                raise PlatformError("INVALID_ARGUMENT", "证据游标超出当前任务的可用范围。")
        rows = self.store.read_events(
            task_id, after_sequence=after_sequence, limit=payload["limit"] + 1,
            earliest_sequence=earliest_sequence,
        )
        has_more = len(rows) > payload["limit"]
        rows = rows[: payload["limit"]]
        items = [self._observation(row) for row in rows]
        next_cursor = f"{task_id}:{rows[-1]['sequence']}" if rows else cursor
        return self._success(
            payload,
            task_id,
            task["control_revision"],
            "ok",
            {
                "items": items,
                "next_cursor": next_cursor,
                "has_more": has_more,
                "gap": bool(self.store.source_event_gaps(task_id)),
            },
        )

    def _tool_request_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload)
        payload.setdefault("idempotency_key", payload["request_id"])
        if payload["kind"] == "pause":
            raise PlatformError(
                "UNSUPPORTED_CAPABILITY",
                "当前执行器不支持暂停；未改变作业状态。",
                side_effect_state="not_started",
                retry_policy="after_fix",
            )
        scope = payload["task_id"]
        task = self._require_task(payload["task_id"])
        key = payload["idempotency_key"]
        digest = self._idempotency_digest(payload)
        idempotency_scope = "request_stop:" + scope
        job_id = payload.get("job_id")
        if job_id:
            jobs = [self.store.get_job_for_task(task["task_id"], job_id)]
            if jobs[0] is None or jobs[0].get("export_source_job_id"):
                raise PlatformError("TARGET_MISSING", "指定作业不属于当前任务或不存在。")
        else:
            task_jobs = [
                job for job in self.store.list_jobs_for_task(task["task_id"])
                if not job.get("export_source_job_id")
            ]
            jobs = [
                job
                for job in task_jobs
                if job["job_state"] in {"queued", "running", "stop_requested", "reconciling"}
            ]
            if not jobs and task_jobs:
                jobs = [task_jobs[0]]
            if not jobs:
                raise PlatformError("TARGET_MISSING", "当前任务没有可停止的作业。")
        existing = self.store.reserve_idempotency(idempotency_scope, key, digest)
        if existing is not None:
            if existing["payload_hash"] != digest:
                raise PlatformError("IDEMPOTENCY_CONFLICT", "幂等键已用于不同请求内容。")
            if existing["state"] == "complete" and existing["response"] is not None:
                return existing["response"]
        stop_request_id = "stop-" + hashlib.sha256(
            f"{scope}:{key}:{digest}".encode("utf-8")
        ).hexdigest()[:32]
        stop_states: list[str] = []
        side_effect_states: list[str] = []
        for job in jobs:
            current_job_id = job["job_id"]
            context = self._execution_contexts.get(current_job_id)
            if job["job_state"] == "completed":
                stop_states.append("already_terminal")
                side_effect_states.append("present")
            elif job["job_state"] == "cancelled":
                stop_states.append("stopped")
                side_effect_states.append("absent")
            elif job["job_state"] == "failed":
                stop_states.append("already_terminal")
                side_effect_states.append(job.get("side_effect_state", "unknown"))
            elif job["job_state"] == "reconciling":
                stop_states.append("unknown")
                side_effect_states.append("unknown")
            elif job["job_state"] == "queued":
                if context is not None:
                    context.cancelled.set()
                self._finish_cancelled_job(job, "absent")
                stop_states.append("stopped")
                side_effect_states.append("absent")
            elif job["job_state"] in {"running", "stop_requested"}:
                if context is not None:
                    context.cancelled.set()
                job.update(job_state="stop_requested", next_action="poll")
                self.store.save_job(job)
                self.store.append_event(
                    task["task_id"],
                    "stop_requested",
                    {"job_id": current_job_id, "stop_request_id": stop_request_id},
                    current_job_id,
                )
                stop_states.append("requested")
                side_effect_states.append("unknown")
            else:
                stop_states.append("already_terminal")
                side_effect_states.append("unknown")
        if "unknown" in stop_states:
            stop_state = "unknown"
        elif "requested" in stop_states:
            stop_state = "requested"
        elif all(state == "stopped" for state in stop_states):
            stop_state = "stopped"
        else:
            stop_state = "already_terminal"
        if "unknown" in side_effect_states:
            side_effect_state = "unknown"
        elif "present" in side_effect_states:
            side_effect_state = "present"
        elif "absent" in side_effect_states:
            side_effect_state = "absent"
        else:
            side_effect_state = "not_started"
        response = self._success(
            payload,
            task["task_id"],
            task["control_revision"],
            "ok",
            {
                "stop_request_id": stop_request_id,
                "accepted": True,
                "stop_state": stop_state,
                "side_effect_state": side_effect_state,
            },
        )
        self._complete_idempotency("request_stop", scope, payload, response)
        return response

    def _tool_export_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self._require_task(payload["task_id"])
        task_id = task["task_id"]
        cached = self._peek_idempotency("export_case", task_id, payload)
        if cached is not None:
            return cached
        self._check_control_revision(task, payload["expected_control_revision"])
        if payload["package_type"] != "work_record" or self._export_root is None:
            raise PlatformError(
                "ARTIFACT_NOT_READY", "当前仅可从已配置导出目录的服务生成工作记录。",
                side_effect_state="not_started", retry_policy="after_fix",
            )
        if payload["plan_revision"] != task["plan_revision"]:
            raise PlatformError("PLAN_STALE", "导出请求与当前计划版本不一致。")
        source = next(
            (job for job in self.store.list_jobs_for_task(task_id)
             if job["run_id"] == payload["run_id"] and not job.get("export_source_job_id")),
            None,
        )
        if source is None or source["job_state"] not in {"completed", "failed", "cancelled"}:
            raise PlatformError("ARTIFACT_NOT_READY", "当前任务中没有已结束且结果已确认的对应运行。")
        if source["plan_revision"] != payload["plan_revision"]:
            raise PlatformError("PLAN_STALE", "运行所用计划版本与导出请求不一致。")
        events = self.store.read_events(task_id, limit=-1, job_id=source["job_id"])
        export_job_id = self._new_id("job")
        record = {
            "package_type": "work_record",
            "task_id": task_id,
            "plan_revision": source["plan_revision"],
            "run_id": source["run_id"],
            "source_job_id": source["job_id"],
            "source_job_state": source["job_state"],
            "blocked_reason": source.get("blocked_reason"),
            "completed_step_ids": source.get("completed_step_ids", []),
            "reports": source["reports"],
            "events": events,
            "quality": {
                "reviewed_tutorial": False,
                "verified_video": None,
                "project_version_consistency": None,
            },
            "usage": {
                "host_model_requests": None,
                "host_model_tokens": None,
                "host_model_cost": None,
                "plugin_model_requests": 0,
                "local_segment_dispatches": sum(event["event_type"] == "segment_dispatched" for event in events),
            },
        }
        content = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        destination = self._export_root / (export_job_id + ".json")
        staging = destination.with_suffix(".tmp")
        artifact = {
            "artifact_id": self._new_id("artifact"), "role": "work_record",
            "status": "ready", "media_type": "application/json", "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(), "resource_id": payload["output_resource_id"],
        }
        export_job = {
            **source,
            "job_id": export_job_id,
            "job_state": "completed",
            "stage_state": "idle",
            "attempt_state": "succeeded",
            "progress": 1.0,
            "blocked_reason": None,
            "next_action": "none",
            "export_source_job_id": source["job_id"],
            "completed_step_ids": [],
            "reports": [],
            "artifacts": [artifact],
        }
        response = self._success(
            payload, task_id, task["control_revision"], "accepted", {"job_id": export_job_id},
        )
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            staging.write_bytes(content)
            staging.replace(destination)
            self.store.persist_queued_job(
                export_job, {"source_job_id": source["job_id"], "artifact_id": artifact["artifact_id"]},
                "export_case:" + task_id, payload["idempotency_key"], response,
                event_type="work_record_exported", completed_payload_hash=self._idempotency_digest(payload),
            )
        except (OSError, sqlite3.Error) as exc:
            for path in (staging, destination):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise PlatformError(
                "NOT_READY", "工作记录写入失败。请检查本地输出目录和数据库。",
                side_effect_state="unknown", retry_policy="reconcile_first",
            ) from exc
        return response

    def _require_task(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise PlatformError("TARGET_MISSING", "未找到该任务。")
        return task

    @staticmethod
    def _check_control_revision(task: dict[str, Any], expected: int) -> None:
        if expected != task["control_revision"]:
            raise PlatformError("CONTROL_CONFLICT", "控制版本已变化；未开始新的写入。")

    @staticmethod
    def _check_task_workspace_context(task: dict[str, Any], adapter: Any) -> None:
        workspace = (task.get("workflow") or {}).get("workspace") or {}
        task_path = workspace.get("project_path")
        reference_project = (task.get("workflow") or {}).get("reference_project") or {}
        reference_path = reference_project.get("project_path")
        if getattr(adapter, "simulation_only", False):
            return
        bound_path = getattr(adapter, "expected_project_root", None)
        target_path = task_path or bound_path
        if reference_path and not target_path:
            raise PlatformError(
                "NOT_READY",
                "参考复刻任务尚未绑定目标工作区；未执行任何操作。",
                side_effect_state="not_started",
                retry_policy="after_fix",
                details=[{
                    "code": "REFERENCE_WORKSPACE_UNBOUND",
                    "field": "workflow.workspace.project_path",
                    "message": "需要已绑定的 agent 目标工作区路径。",
                }],
            )
        FrameworkService._check_reference_workspace_separation(target_path, reference_path)
        if not task_path:
            return
        if not bound_path:
            raise PlatformError(
                "NOT_READY",
                "任务指定了 Unity 工作区，但当前适配器尚未绑定工程路径；未执行任何操作。",
                side_effect_state="not_started",
                retry_policy="after_fix",
                details=[{
                    "code": "UNITY_WORKSPACE_UNBOUND",
                    "field": "workflow.workspace.project_path",
                    "message": str(task_path),
                }],
            )
        requested = os.path.normcase(str(Path(task_path).expanduser().resolve(strict=False)))
        bound = os.path.normcase(str(Path(bound_path).expanduser().resolve(strict=False)))
        if requested != bound:
            raise PlatformError(
                "NOT_READY",
                "任务指定的 Unity 工作区与当前已绑定工程不一致；未执行任何操作。",
                side_effect_state="not_started",
                retry_policy="after_fix",
                details=[{
                    "code": "UNITY_WORKSPACE_MISMATCH",
                    "field": "workflow.workspace.project_path",
                    "message": f"任务路径：{requested}；当前绑定：{bound}",
                }],
            )

    @staticmethod
    def _check_reference_workspace_separation(
        workspace_path: Any, reference_path: Any
    ) -> None:
        if not workspace_path or not reference_path:
            return
        workspace_root = os.path.normcase(
            str(Path(str(workspace_path)).expanduser().resolve(strict=False))
        )
        reference_root = os.path.normcase(
            str(Path(str(reference_path)).expanduser().resolve(strict=False))
        )
        try:
            common_root = os.path.normcase(os.path.commonpath([workspace_root, reference_root]))
        except ValueError:
            return
        if common_root in {workspace_root, reference_root}:
            raise PlatformError(
                "SCOPE_DENIED",
                "参考工程与 agent 工作区存在包含关系；为保护只读来源，未创建任务或执行操作。",
                side_effect_state="not_started",
                retry_policy="after_fix",
                details=[{
                    "code": "REFERENCE_WORKSPACE_OVERLAP",
                    "field": "workflow.reference_project.project_path",
                    "message": f"参考工程：{reference_root}；agent 工作区：{workspace_root}",
                }],
            )

    @staticmethod
    def _ordered_segment_steps(plan: dict[str, Any], segment: dict[str, Any]) -> list[dict[str, Any]]:
        steps = {step["step_id"]: step for step in plan["steps"]}
        selected = set(segment["step_ids"])
        visited: set[str] = set()
        ordered: list[dict[str, Any]] = []

        def visit(step_id: str) -> None:
            if step_id in visited:
                return
            visited.add(step_id)
            for dependency in steps[step_id]["depends_on"]:
                if dependency in selected:
                    visit(dependency)
            ordered.append(steps[step_id])

        for step_id in segment["step_ids"]:
            visit(step_id)
        return ordered

    def _check_step_dependencies(self, task: dict[str, Any], selected_steps: list[dict[str, Any]]) -> None:
        selected_ids = {step["step_id"] for step in selected_steps}
        required = {dependency for step in selected_steps for dependency in step["depends_on"]} - selected_ids
        completed = {
            step_id
            for job in self.store.list_jobs_for_task(task["task_id"])
            if job["job_state"] == "completed" and job["plan_revision"] == task["plan_revision"]
            for step_id in job.get("completed_step_ids", [])
        }
        if required - completed:
            raise PlatformError("PRECONDITION_FAILED", "片段前置步骤尚无当前计划版本的核验完成证据。")

    @staticmethod
    def _validate_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
        steps = plan["steps"]
        ids = [step["step_id"] for step in steps]
        issues: list[dict[str, Any]] = []
        if len(ids) != len(set(ids)):
            issues.append({"code": "DUPLICATE_STEP_ID", "field": "plan.steps", "message": "步骤标识必须唯一。"})
            return issues
        known = set(ids)
        graph = {step["step_id"]: set(step["depends_on"]) for step in steps}
        for step_id, dependencies in graph.items():
            if not dependencies.issubset(known):
                issues.append(
                    {"code": "UNKNOWN_DEPENDENCY", "field": "plan.steps", "message": f"步骤 {step_id} 引用了不存在的依赖。"}
                )
        for segment in plan["segments"]:
            if any(step_id not in known for step_id in segment["step_ids"]):
                issues.append(
                    {
                        "code": "UNKNOWN_SEGMENT_STEP",
                        "field": "plan.segments.step_ids",
                        "message": f"片段 {segment['segment_id']} 引用了不在计划中的步骤。",
                    }
                )
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(step_id: str) -> bool:
            if step_id in visiting:
                return False
            if step_id in visited:
                return True
            visiting.add(step_id)
            for dependency in graph.get(step_id, set()):
                if dependency in graph and not visit(dependency):
                    return False
            visiting.remove(step_id)
            visited.add(step_id)
            return True

        if not issues and any(not visit(step_id) for step_id in graph):
            issues.append({"code": "DEPENDENCY_CYCLE", "field": "plan.steps.depends_on", "message": "步骤依赖关系存在环。"})
        return issues

    def _begin_idempotency(self, tool: str, scope: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        key = payload["idempotency_key"]
        digest = self._idempotency_digest(payload)
        existing = self.store.reserve_idempotency(tool + ":" + scope, key, digest)
        return self._resolve_idempotency(existing, digest)

    def _peek_idempotency(self, tool: str, scope: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        key = payload["idempotency_key"]
        digest = self._idempotency_digest(payload)
        existing = self.store.get_idempotency(tool + ":" + scope, key)
        return self._resolve_idempotency(existing, digest)

    def _idempotency_digest(self, payload: dict[str, Any]) -> str:
        stable_payload = {name: value for name, value in payload.items() if name != "request_id"}
        return hashlib.sha256(self.store.canonical_json(stable_payload).encode("utf-8")).hexdigest()

    @staticmethod
    def _resolve_idempotency(existing: dict[str, Any] | None, digest: str) -> dict[str, Any] | None:
        if existing is None:
            return None
        if existing["payload_hash"] != digest:
            raise PlatformError("IDEMPOTENCY_CONFLICT", "幂等键已用于不同请求内容。")
        if existing["state"] == "complete" and existing["response"] is not None:
            return existing["response"]
        raise PlatformError(
            "TIMEOUT_UNKNOWN",
            "该幂等请求已有未确认尝试；必须先对账，不能自动重发。",
            side_effect_state="unknown",
            retry_policy="reconcile_first",
        )

    def _complete_idempotency(
        self,
        tool: str,
        scope: str,
        payload: dict[str, Any],
        response: dict[str, Any],
        *,
        job_id: str | None = None,
    ) -> None:
        self.store.complete_idempotency(tool + ":" + scope, payload["idempotency_key"], response, job_id)

    @staticmethod
    def _observation(row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload"]
        if row["event_type"] == "source_event":
            return {
                "event_id": row["event_id"],
                "stream_id": payload["stream_id"],
                "source_id": payload["source_id"],
                "source_sequence": payload["source_sequence"],
                "session_generation": payload["generation"],
                "received_sequence": row["sequence"],
                "captured_at_ms": payload["captured_at_ms"],
                "received_at_ms": payload["received_at_ms"],
                "payload_schema": payload["payload_schema"],
                "payload": payload["payload"],
                "event_kind": payload["event_kind"],
                "action_id": None,
                "attempt_id": None,
                "snapshot": None,
                "artifact_refs": [],
                "message": payload["source_event_type"],
            }
        observation = {
            "event_id": row["event_id"],
            "stream_id": "stream_" + row["task_id"],
            "source_id": "framework",
            "source_sequence": row["sequence"],
            "session_generation": 1,
            "received_sequence": row["sequence"],
            "captured_at_ms": None,
            "received_at_ms": None,
            "payload_schema": None,
            "payload": payload,
            "event_kind": "action" if "segment" in row["event_type"] or "write" in row["event_type"] else "state",
            "action_id": None,
            "attempt_id": None,
            "snapshot": None,
            "artifact_refs": [],
            "message": row["event_type"],
        }
        if row["event_type"] == "adapter_observation":
            observation.update(
                source_id=payload["source_id"], captured_at_ms=payload["captured_at_ms"],
                received_at_ms=payload["received_at_ms"], payload_schema="teaching.adapter_flow@0.1",
                action_id=payload["action_id"], attempt_id=payload["attempt_id"],
                event_kind="verification" if payload["phase"] == "verification" else "state",
            )
        return observation

    @staticmethod
    def _new_id(prefix: str) -> str:
        return prefix + "_" + uuid.uuid4().hex

    @staticmethod
    def _success(
        payload: dict[str, Any],
        task_id: str | None,
        control_revision: int | None,
        outcome: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        return ResponseEnvelope.model_validate(
            {
                "contract_version": "0.2",
                "request_id": payload.get("request_id", "req-invalid"),
                "task_id": task_id,
                "control_revision": control_revision,
                "outcome": outcome,
                "data": data,
                "error": None,
            }
        ).model_dump(mode="json")

    @staticmethod
    def _error(
        request_id: str,
        task_id: str | None,
        control_revision: int | None,
        code: str,
        message: str,
        side_effect_state: str,
        retry_policy: str,
        details: list[dict[str, str | None]] | None = None,
    ) -> dict[str, Any]:
        return {
            "contract_version": "0.2",
            "request_id": request_id if isinstance(request_id, str) and request_id else "req-invalid",
            "task_id": task_id,
            "control_revision": control_revision,
            "outcome": "error",
            "data": None,
            "error": {
                "code": code,
                "message": message[:2048] or code,
                "side_effect_state": side_effect_state,
                "retry_policy": retry_policy,
                "details": details or [],
                "evidence_refs": [],
            },
        }


#: 动作前缀与适配器家族的映射；未列出的前缀默认与前缀同名。
_ACTION_ADAPTER_FAMILIES: dict[str, str] = {"synthetic": "simulation"}

_ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")


def _wire_session_id(session_id: str | None) -> str | None:
    """契约要求 Id 以字母开头；MCP 会话是 UUID，可能以数字开头，这里加可追溯前缀。"""
    if not session_id:
        return None
    if _ID_PATTERN.match(session_id):
        return session_id
    return ("unity:" + session_id)[:128]


SOFTWARE_MODE_ENV = "AI_TEACHING_PLATFORM_SOFTWARE"
"""部署开关：``simulation`` 强制纯合成（测试与无软件环境），其余取值按目录接入真实软件。"""


def resolve_software_mode(explicit: str | None = None) -> str:
    """决定默认服务是否接入真实软件；显式参数优先于环境变量。"""
    value = explicit if explicit is not None else os.environ.get(SOFTWARE_MODE_ENV, "")
    mode = str(value or "auto").strip().lower()
    return "simulation" if mode == "simulation" else "auto"


def create_default_service(
    project_root: Path | str,
    database_path: str | Path = ":memory:",
    *,
    software_mode: str | None = None,
    recipe_runner: Callable[..., dict[str, Any]] | None = None,
) -> FrameworkService:
    from ..adapters.fake import FakeAdapter

    root = Path(project_root)
    connection_manager = ConnectionManager.from_catalog(root / "connection_catalog")
    extra_adapters: list[Any] = []
    software_probes: dict[str, Callable[[], dict[str, Any]]] = {}
    unity = (
        None
        if resolve_software_mode(software_mode) == "simulation"
        else _unity_read_only_adapter(connection_manager)
    )
    if unity is not None:
        adapter, probe = unity
        extra_adapters.append(adapter)
        software_probes["unity"] = probe
    evidence_store = None
    if str(database_path) != ":memory:":
        evidence_path = str(database_path)
        if evidence_path.endswith(".sqlite3"):
            evidence_path = evidence_path[: -len(".sqlite3")] + "-evidence.sqlite3"
        else:
            evidence_path = evidence_path + "-evidence.sqlite3"
        evidence_store = EvidenceStore(evidence_path)

    template_executor = None
    template_actions: frozenset[str] = frozenset()
    if resolve_software_mode(software_mode) != "simulation":
        wired = _unity_template_executor_factory(connection_manager)
        if wired is not None:
            template_executor, write_probe, template_actions = wired
            software_probes["unity_write"] = write_probe
    return FrameworkService(
        registry=ContractRegistry.load(root),
        store=FrameworkStore(database_path),
        adapter=FakeAdapter.from_project_samples(root),
        connection_manager=connection_manager,
        extra_adapters=extra_adapters,
        software_probes=software_probes,
        template_root=root / "templates" / "unity",
        template_executor_factory=template_executor,
        template_actions=template_actions,
        recipe_runner=recipe_runner if resolve_software_mode(software_mode) != "simulation" else None,
        evidence_store=evidence_store,
        export_root=Path(database_path).resolve().parent / "exports" if evidence_store is not None else None,
    )


def _unity_template_executor_factory(
    manager: ConnectionManager,
) -> tuple[Callable[[dict[str, Any]], Any], Any, frozenset[str]] | None:
    """按连接目录里显式声明 scene_write 的候选装配模板执行器；未声明则不开放写入。"""

    candidates = [
        item for item in manager.candidates if item.app_family == "unity" and "scene_write" in item.capabilities
    ]
    if not candidates:
        return None
    selected = max(candidates, key=lambda item: item.priority)
    configuration = selected.configuration
    server_info = (configuration.get("dependencies") or {}).get("server_info") or {}
    if not configuration.get("endpoint") or not server_info.get("name"):
        return None

    from ..adapters.unity_actions import UnityActionExecutor, UnityToolCaller, grant_for_template

    caller = UnityToolCaller(
        endpoint=configuration["endpoint"],
        expected_project_root=configuration["expected_project_root"],
        expected_version=selected.version,
        expected_instance_name=configuration["expected_instance_name"],
        expected_server_name=server_info["name"],
        expected_server_version=server_info["version"],
    )
    scope = configuration.get("template_scope") or configuration.get("write_scope") or {}
    scene_path = scope.get("scene")
    project_root = configuration["expected_project_root"]
    instance_name = configuration["expected_instance_name"]

    actions = frozenset(str(item) for item in scope.get("actions") or ())

    from ..connectors.readiness import UnityReadinessProbe
    from ..connectors.unity_mcp import UnityMCPConnector

    probe_connector = UnityMCPConnector(
        endpoint=configuration["endpoint"],
        expected_project_root=project_root,
        expected_version=selected.version,
        expected_instance_name=instance_name,
        expected_server_name=server_info["name"],
        expected_server_version=server_info["version"],
    )
    write_probe = UnityReadinessProbe(
        probe_connector,
        candidate_id=selected.candidate_id,
        expected_version=selected.version,
        expected_project_root=project_root,
        read_only=True,
    )

    def factory(template: dict[str, Any]) -> Any:
        budget = template.get("budget") or {}
        uses = int(budget.get("max_steps", 1)) + int(budget.get("max_retries", 0)) + 2
        grant = grant_for_template(template, project_root=project_root, scene_path=scene_path, uses=uses)
        return UnityActionExecutor(
            caller,
            project_root=project_root,
            instance_name=instance_name,
            scene_path=scene_path,
            grant=grant,
        )

    return factory, write_probe, actions


def _unity_read_only_adapter(
    manager: ConnectionManager,
) -> tuple[Any, Callable[[], dict[str, Any]]] | None:
    """按连接目录接入 Unity 只读适配器；目录缺项时保持纯合成服务，不影响既有流程。"""
    candidates = [item for item in manager.candidates if item.app_family == "unity"]
    if not candidates:
        return None
    version = candidates[0].version
    selected, _reasons = manager.select("unity", version, {"read", "scene_read"})
    if selected is None:
        return None
    configuration = selected.configuration
    dependencies = configuration.get("dependencies") or {}
    server_info = dependencies.get("server_info") or {}
    if not configuration.get("endpoint") or not server_info.get("name"):
        return None

    from ..adapters.unity import UnityReadOnlyAdapter
    from ..connectors.readiness import UnityReadinessProbe
    from ..connectors.unity_mcp import UnityMCPConnector

    connector = UnityMCPConnector(
        endpoint=configuration["endpoint"],
        expected_project_root=configuration["expected_project_root"],
        expected_version=selected.version,
        expected_instance_name=configuration["expected_instance_name"],
        expected_server_name=server_info["name"],
        expected_server_version=server_info["version"],
    )
    probe = UnityReadinessProbe(
        connector,
        candidate_id=selected.candidate_id,
        expected_version=selected.version,
        expected_project_root=configuration["expected_project_root"],
        read_only=True,
    )
    adapter = UnityReadOnlyAdapter(
        probe,
        candidate_id=selected.candidate_id,
        expected_version=selected.version,
        expected_project_root=configuration["expected_project_root"],
    )
    return adapter, probe
