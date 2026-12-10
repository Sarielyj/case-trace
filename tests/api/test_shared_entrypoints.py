from __future__ import annotations

import asyncio

from httpx import ASGITransport, AsyncClient

from teaching_platform.agent.api import create_app
from teaching_platform.agent.mcp_server import MCPBridge


def test_http_and_mcp_share_catalog_and_core_service(service, registry, sample_payload):
    app = create_app(service)
    payload = sample_payload("valid.request.get_capabilities")

    async def post():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/v0.2/tools/get_capabilities", json=payload)

    response = asyncio.run(post())
    bridge = MCPBridge(service, registry)
    tools = bridge.list_tools()
    mcp_response = bridge.call_tool("get_capabilities", payload)

    assert response.status_code == 200
    assert response.json() == mcp_response.structuredContent
    assert [tool.name for tool in tools] == list(registry.tool_names)
    assert tools[0].inputSchema == registry.tool_schema("get_capabilities").input_schema


def test_http_returns_contract_error_for_bad_request(service, sample_payload):
    app = create_app(service)
    payload = sample_payload("valid.request.get_capabilities")
    payload["unexpected"] = True

    async def post():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/v0.2/tools/get_capabilities", json=payload)

    response = asyncio.run(post())

    assert response.status_code == 200
    assert response.json()["outcome"] == "error"
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"


def test_c10_fake_teacher_review_tool_is_not_exposed_or_accepted(service, registry, sample_payload):
    app = create_app(service)
    payload = sample_payload("valid.request.get_capabilities")
    bridge = MCPBridge(service, registry)

    async def post():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/v0.2/tools/submit_review", json=payload)

    response = asyncio.run(post())
    mcp_response = bridge.call_tool("submit_review", payload)

    assert "submit_review" not in [tool.name for tool in bridge.list_tools()]
    assert response.status_code == 404
    assert mcp_response.isError is True
    assert mcp_response.structuredContent is None


def test_c03_http_and_mcp_old_revision_race_accepts_only_one_plan(service, registry, sample_payload):
    created = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    requests = [sample_payload("valid.request.submit_plan") for _ in range(2)]
    for index, request in enumerate(requests, start=1):
        request.update(
            task_id=created["task_id"],
            idempotency_key=f"entry-race-{index}",
            request_id=f"req-entry-race-{index}",
        )
    app = create_app(service)
    bridge = MCPBridge(service, registry)

    async def call_both():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            http_call = asyncio.create_task(
                client.post("/api/v0.2/tools/submit_plan", json=requests[0])
            )
            mcp_call = asyncio.to_thread(bridge.call_tool, "submit_plan", requests[1])
            return await asyncio.gather(http_call, mcp_call)

    http_response, mcp_response = asyncio.run(call_both())
    outcomes = [http_response.json()["outcome"], mcp_response.structuredContent["outcome"]]

    assert sorted(outcomes) == ["error", "ok"]
    conflict = (
        http_response.json()
        if http_response.json()["outcome"] == "error"
        else mcp_response.structuredContent
    )
    assert conflict["error"]["code"] == "CONTROL_CONFLICT"
    assert service.store.get_task(created["task_id"])["plan_revision"] == 1


def test_mcp_catalog_marks_read_only_and_write_tools(service, registry):
    tools = {tool.name: tool for tool in MCPBridge(service, registry).list_tools()}

    assert tools["get_capabilities"].annotations.readOnlyHint is True
    assert tools["get_evidence"].annotations.readOnlyHint is True
    assert tools["run_segment"].annotations.readOnlyHint is False
    assert tools["request_stop"].annotations.readOnlyHint is False


def test_health_reports_the_real_software_composition(project_root):
    from teaching_platform.agent.api import service_mode
    from teaching_platform.core.service import create_default_service

    with_real = create_default_service(project_root)
    try:
        assert service_mode(with_real) == "read_only_software+simulation"
    finally:
        with_real.close()

    simulated = create_default_service(project_root, software_mode="simulation")
    try:
        assert service_mode(simulated) == "simulation_only"
    finally:
        simulated.close()


def test_runtime_forwards_software_mode(project_root):
    from teaching_platform.agent.runtime import create_runtime

    runtime = create_runtime(project_root, ":memory:", software_mode="simulation")
    try:
        assert runtime.service.adapters.families == ("simulation",)
    finally:
        runtime.service.close()
