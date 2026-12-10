from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse

from ..core.contracts import ContractValidationError
from ..core.service import FrameworkService
from ..evidence.timeline import build_timeline, state_diff, teacher_answers


def service_mode(service: FrameworkService) -> str:
    """如实反映当前服务的软件组合：只有合成适配器时才是纯合成。"""
    families = {family for family in service.adapters.families if getattr(service.adapters.get(family), "simulation_only", False) is False}
    return "read_only_software+simulation" if families else "simulation_only"


def unity_project_roots(bundle_root: Path | None) -> list[Path]:
    """只从连接目录读取已知 Unity 工程根，避免把任意路径交给时间线。"""

    if bundle_root is None:
        return []
    catalog = Path(bundle_root) / "connection_catalog"
    roots: list[Path] = []
    if not catalog.is_dir():
        return roots
    for path in sorted(catalog.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for candidate in payload.get("candidates") or []:
            config = candidate.get("configuration") or {}
            root = config.get("expected_project_root") or config.get("project_root")
            if isinstance(root, str) and root.strip():
                roots.append(Path(root))
    return roots


def _resolve_frame(reference: str, roots: list[Path]) -> Path | None:
    candidate = Path(reference)
    if candidate.is_absolute():
        for root in roots:
            try:
                candidate.resolve().relative_to(root.resolve())
            except (ValueError, OSError):
                continue
            return candidate if candidate.is_file() else None
        return None
    for root in roots:
        path = root / reference
        if path.is_file():
            return path
    return None


def _evidence_or_503(service: FrameworkService) -> Any:
    store = getattr(service, "evidence", None)
    if store is None:
        raise HTTPException(status_code=503, detail="当前服务没有配置证据库；时间线不可用。")
    return store


def build_app(
    service: FrameworkService, *, bundle_root: str | Path | None = None
) -> FastAPI:
    mode = service_mode(service)
    roots = unity_project_roots(Path(bundle_root) if bundle_root else None)
    app = FastAPI(title="AI 教学案例平台本地执行服务", version="0.1.0", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "mode": mode}

    @app.post("/api/v0.2/tools/{tool_name}")
    def call_tool(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.call_tool(tool_name, payload)
        except ContractValidationError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v0.2/timeline/runs")
    def timeline_runs(limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
        store = _evidence_or_503(service)
        orphans = store.orphan_action_ids()
        return {
            "runs": store.runs(limit=limit),
            "orphans": len(orphans),
            "notice": "时间线只列出有运行上下文的记录；缺少运行根的证据单独计数，不冒充一次运行。",
        }

    @app.get("/api/v0.2/timeline")
    def timeline(run_id: str = Query(min_length=1)) -> dict[str, Any]:
        store = _evidence_or_503(service)
        rows = store.list_run(run_id)
        if not rows:
            raise HTTPException(status_code=404, detail="没有找到该运行的证据。")
        records = [(row["sequence"], row["action_id"], row["stage"], row["payload"]) for row in rows]
        payload = build_timeline(
            records,
            run_id=run_id,
            project_roots=[str(item) for item in roots],
        )
        states = [row["payload"] for row in rows if row["stage"] in {"initial_state", "state_after"}]
        diff = state_diff(states[0], states[-1]) if len(states) >= 2 else {"added": [], "removed": [], "changed": [], "identical": True}
        payload["state_diff"] = diff
        payload["questions"] = teacher_answers(payload, diff=diff)
        payload["evidence_range"] = {"first": rows[0]["sequence"], "last": rows[-1]["sequence"], "count": len(rows)}
        return payload

    @app.get("/api/v0.2/timeline/frame")
    def timeline_frame(run_id: str = Query(min_length=1), sequence: int = Query(ge=1)) -> FileResponse:
        store = _evidence_or_503(service)
        rows = store.list_run(run_id)
        row = next((item for item in rows if item["sequence"] == sequence), None)
        if row is None:
            raise HTTPException(status_code=404, detail="没有找到该证据条目。")
        payload = row["payload"]
        reference = payload.get("ref") or payload.get("path") if isinstance(payload, dict) else None
        if not isinstance(reference, str) or not reference:
            raise HTTPException(status_code=404, detail="该证据条目没有画面引用。")
        path = _resolve_frame(reference, roots)
        if path is None:
            raise HTTPException(status_code=404, detail="画面文件不可用；请核对 Unity 工程是否仍在该路径。")
        return FileResponse(path)

    @app.get("/timeline", response_class=HTMLResponse)
    def timeline_page() -> Any:
        page = Path(bundle_root) / "web" / "timeline.html" if bundle_root else None
        if page is None or not page.is_file():
            raise HTTPException(status_code=404, detail="时间线页面未安装。")
        return HTMLResponse(page.read_text(encoding="utf-8"))

    return app


def create_app(service: FrameworkService, *, bundle_root: str | Path | None = None) -> FastAPI:
    return build_app(service, bundle_root=bundle_root)
