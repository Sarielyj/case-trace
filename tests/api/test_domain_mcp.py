from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_four_domains_complete_through_real_stdio_mcp_without_unity_assets(project_root, sample_payload, tmp_path):
    cases = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"]
    isolated_root = tmp_path / "generic-runtime"
    isolated_root.mkdir()
    shutil.copytree(project_root / "contracts", isolated_root / "contracts")
    shutil.copytree(project_root / "connection_catalog", isolated_root / "connection_catalog")
    assert not (isolated_root / "samples").exists()

    async def round_trip():
        env = os.environ.copy()
        env["AI_TEACHING_PLATFORM_DB"] = str(tmp_path / "domain-mcp.sqlite3")
        source_root = str(project_root / "src")
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [source_root, env.get("PYTHONPATH", "")]))
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "teaching_platform.agent.mcp_server"],
            env=env, cwd=isolated_root,
        )
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert {tool.name for tool in tools.tools} >= {"submit_plan", "run_segment", "get_evidence"}
                for index, case in enumerate(cases):
                    create = sample_payload("valid.request.create_case")
                    create.update(source_resource_id=case["sample_id"], idempotency_key=f"create-domain-{index}")
                    created = (await session.call_tool("create_case", create)).structuredContent
                    task_id = created["task_id"]
                    plan = sample_payload("valid.request.submit_plan")
                    plan["task_id"] = task_id
                    plan["plan"]["steps"][0].update(operation=case["operation"], recipe_id="recipe-synthetic-domain-v1")
                    submitted = (await session.call_tool("submit_plan", plan)).structuredContent
                    assert submitted["data"]["validation"] == "valid", submitted
                    run = sample_payload("valid.request.run_segment")
                    run.update(task_id=task_id, expected_control_revision=submitted["control_revision"])
                    accepted = (await session.call_tool("run_segment", run)).structuredContent
                    assert accepted["outcome"] == "accepted", accepted
                    query = sample_payload("valid.request.get_job")
                    query["job_id"] = accepted["data"]["job_id"]
                    deadline = asyncio.get_running_loop().time() + 3
                    while True:
                        job = (await session.call_tool("get_job", query)).structuredContent["data"]
                        if job["job_state"] in {"completed", "failed", "reconciling"}:
                            break
                        assert asyncio.get_running_loop().time() < deadline, "MCP 领域作业未完成。"
                        await asyncio.sleep(0.01)
                    assert job["job_state"] == "completed", job
                    evidence = sample_payload("valid.request.get_evidence")
                    evidence["task_id"] = task_id
                    events = (await session.call_tool("get_evidence", evidence)).structuredContent["data"]["items"]
                    phases = {e["payload"]["phase"]: e for e in events if e["message"] == "adapter_observation"}
                    assert phases["after"]["payload"]["data"] == case["expected_after"]
                    assert phases["verification"]["payload"]["data"]["scope"] == "synthetic"
                    assert phases["recording"]["payload"]["data"]["state"] == "not_started"
                    assert all(r["state"] == "needs_review" for r in job["reports"])
                    refs = {phases[k]["event_id"] for k in ("before", "after", "verification")}
                    assert all(refs.issubset(s["evidence_refs"]) for s in phases["teaching"]["payload"]["data"]["steps"])

    asyncio.run(round_trip())
