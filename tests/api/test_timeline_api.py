from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from teaching_platform.agent.api import create_app, unity_project_roots
from teaching_platform.evidence.store import EvidenceStore

PNG_HEADER = b"\x89PNG\r\n\x1a\nframe"


def _get(app, path: str):
    async def run():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(run())


def _bundle(tmp_path: Path) -> Path:
    root = tmp_path / "bundle"
    (root / "web").mkdir(parents=True, exist_ok=True)
    (root / "web" / "timeline.html").write_text("<html><body>timeline</body></html>", encoding="utf-8")
    unity = tmp_path / "unity"
    (unity / "Assets" / "Screenshots").mkdir(parents=True, exist_ok=True)
    (unity / "Assets" / "Screenshots" / "before.png").write_bytes(PNG_HEADER)
    catalog = root / "connection_catalog"
    catalog.mkdir(exist_ok=True)
    (catalog / "unity.json").write_text(
        json.dumps(
            {
                "candidates": [
                    {
                        "candidate_id": "unity.demo",
                        "app_family": "unity",
                        "configuration": {"expected_project_root": str(unity)},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return root


def _service_with_evidence(service, tmp_path: Path) -> EvidenceStore:
    """写入一次真实形态的运行：运行根的记录 + 挂在 `run_id-step` 下的步骤记录。"""

    store = EvidenceStore(tmp_path / "evidence.sqlite3")
    frame_path = tmp_path / "unity" / "Assets" / "Screenshots" / "before.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    if not frame_path.is_file():
        frame_path.write_bytes(PNG_HEADER)
    digest = hashlib.sha256(frame_path.read_bytes()).hexdigest()

    store.append("demo-run-01", "template_loaded", {"template_id": "unity.demo.v1"})
    store.append("demo-run-01", "initial_state", {"objects": [{"name": "Cube", "position": [0, 0, 0]}]})
    store.append("demo-run-01-move", "request", {"action": "unity.transform.set", "target_name": "Cube"})
    store.append("demo-run-01-move", "result", {"success": True})
    store.append(
        "demo-run-01-move",
        "screenshot_before",
        {"ref": "Assets/Screenshots/before.png", "exists": True, "size": len(PNG_HEADER), "sha256": digest},
    )
    store.append("demo-run-01-move", "state_after", {"objects": [{"name": "Cube", "position": [1, 0, 0]}]})
    store.append("demo-run-01-move", "reconciliation", {"verdict": "applied"})
    store.append("demo-run-01", "template_report", {"status": "passed"})
    service.evidence = store
    return store


def test_timeline_routes_refuse_without_evidence_store(service, tmp_path: Path) -> None:
    app = create_app(service, bundle_root=_bundle(tmp_path))

    listing = _get(app, "/api/v0.2/timeline/runs")
    timeline = _get(app, "/api/v0.2/timeline?run_id=demo-run-01")

    assert listing.status_code == 503
    assert timeline.status_code == 503
    assert "证据库" in listing.json()["detail"]


def test_timeline_runs_merge_step_records_into_their_run(service, tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    store = _service_with_evidence(service, tmp_path)
    app = create_app(service, bundle_root=bundle)

    listing = _get(app, "/api/v0.2/timeline/runs")

    assert listing.status_code == 200
    runs = listing.json()["runs"]
    assert [item["run_id"] for item in runs] == ["demo-run-01"]
    assert runs[0]["entries"] == 8
    assert runs[0]["actions"] == 2
    store.close()


def test_timeline_payload_comes_from_recorded_evidence(service, tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    store = _service_with_evidence(service, tmp_path)
    app = create_app(service, bundle_root=bundle)

    detail = _get(app, "/api/v0.2/timeline?run_id=demo-run-01")
    body = detail.json()

    assert detail.status_code == 200
    assert body["counts"]["sections"] == 2
    assert body["counts"]["entries"] == 8
    assert body["counts"]["frames"] == 1
    assert body["evidence_range"] == {"first": 1, "last": 8, "count": 8}
    step = body["sections"][1]
    assert step["action_id"] == "demo-run-01-move"
    assert [entry["stage"] for entry in step["entries"]] == [
        "request",
        "result",
        "screenshot_before",
        "state_after",
        "reconciliation",
    ]
    assert step["missing"] == []
    store.close()


def test_timeline_reports_state_diff_between_first_and_last_readback(service, tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    store = _service_with_evidence(service, tmp_path)
    app = create_app(service, bundle_root=bundle)

    body = _get(app, "/api/v0.2/timeline?run_id=demo-run-01").json()

    assert body["state_diff"]["changed"] == [
        {"name": "Cube", "field": "position", "before": [0, 0, 0], "after": [1, 0, 0]}
    ]
    assert body["questions"][0]["question"] == "这条记录改动了哪个对象？"
    store.close()


def test_unknown_run_returns_404(service, tmp_path: Path) -> None:
    store = _service_with_evidence(service, tmp_path)
    app = create_app(service, bundle_root=_bundle(tmp_path))

    response = _get(app, "/api/v0.2/timeline?run_id=does-not-exist")

    assert response.status_code == 404
    assert "证据" in response.json()["detail"]
    store.close()


def test_frame_route_serves_the_recorded_file(service, tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    store = _service_with_evidence(service, tmp_path)
    app = create_app(service, bundle_root=bundle)

    frame = _get(app, "/api/v0.2/timeline/frame?run_id=demo-run-01&sequence=5")
    missing = _get(app, "/api/v0.2/timeline/frame?run_id=demo-run-01&sequence=3")

    assert frame.status_code == 200
    assert frame.content.startswith(b"\x89PNG")
    assert missing.status_code == 404
    store.close()


def test_frame_route_does_not_serve_outside_known_projects(service, tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    store = _service_with_evidence(service, tmp_path)
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG_HEADER)
    store.append("demo-run-01-move", "screenshot_after", {"ref": str(outside)})
    app = create_app(service, bundle_root=bundle)

    response = _get(app, "/api/v0.2/timeline/frame?run_id=demo-run-01&sequence=9")

    assert response.status_code == 404
    store.close()


def test_timeline_page_is_served_from_bundle(service, tmp_path: Path) -> None:
    store = _service_with_evidence(service, tmp_path)
    app = create_app(service, bundle_root=_bundle(tmp_path))

    page = _get(app, "/timeline")

    assert page.status_code == 200
    assert "timeline" in page.text
    store.close()


def test_unity_project_roots_reads_catalog(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    roots = unity_project_roots(bundle)

    assert len(roots) == 1
    assert roots[0].name == "unity"
