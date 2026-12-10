from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _server_params(project_root: Path, database: Path, software_mode: str | None) -> StdioServerParameters:
    env = os.environ.copy()
    env["AI_TEACHING_PLATFORM_DB"] = str(database)
    if software_mode is None:
        env.pop("AI_TEACHING_PLATFORM_SOFTWARE", None)
    else:
        env["AI_TEACHING_PLATFORM_SOFTWARE"] = software_mode
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "teaching_platform.agent.mcp_server"],
        env=env,
        cwd=project_root,
    )


def test_real_stdio_protocol_discovers_and_calls_contract_tools(project_root: Path, sample_payload, tmp_path):
    async def round_trip():
        server = _server_params(project_root, tmp_path / "mcp.sqlite3", "simulation")
        async with stdio_client(server) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = await session.list_tools()
                good = await session.call_tool(
                    "get_capabilities", sample_payload("valid.request.get_capabilities")
                )
                bad_request = sample_payload("valid.request.get_capabilities")
                bad_request["unexpected"] = True
                bad = await session.call_tool("get_capabilities", bad_request)
                created = await session.call_tool("create_case", sample_payload("valid.request.create_case"))
                task_id = created.structuredContent["task_id"]
                plan = sample_payload("valid.request.submit_plan")
                plan["task_id"] = task_id
                submitted = await session.call_tool("submit_plan", plan)
                run = sample_payload("valid.request.run_segment")
                run.update(
                    task_id=task_id,
                    expected_control_revision=submitted.structuredContent["control_revision"],
                )
                started = await session.call_tool("run_segment", run)
                stop = sample_payload("valid.request.request_stop")
                stop.update(task_id=task_id, job_id=started.structuredContent["data"]["job_id"], kind="cancel")
                stopped = await session.call_tool("request_stop", stop)
                return tools.tools, good, bad, stopped, Path(str(tmp_path / "mcp.sqlite3"))

    tools, good, bad, stopped, database_path = asyncio.run(round_trip())

    assert [tool.name for tool in tools] == [
        "get_capabilities", "create_case", "submit_plan", "run_segment",
        "get_job", "get_evidence", "request_stop", "export_case",
        "list_templates", "run_recipe", "run_template",
    ]
    assert good.structuredContent["outcome"] == "ok"
    assert bad.structuredContent["error"]["code"] == "INVALID_ARGUMENT"
    assert bad.isError is True
    assert stopped.structuredContent["data"]["accepted"] is True
    assert database_path.exists()


def test_real_stdio_protocol_refuses_unity_writes_in_default_software_mode(
    project_root: Path, sample_payload, tmp_path
):
    """默认部署接入了只读 Unity 适配器：Unity 写入必须被拒绝，且拒绝理由指向只读阶段。"""

    async def round_trip():
        server = _server_params(project_root, tmp_path / "refusal.sqlite3", None)
        async with stdio_client(server) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                created = await session.call_tool("create_case", sample_payload("valid.request.create_case"))
                task_id = created.structuredContent["task_id"]
                plan = sample_payload("valid.request.submit_plan")
                plan["task_id"] = task_id
                submitted = await session.call_tool("submit_plan", plan)
                run = sample_payload("valid.request.run_segment")
                run.update(
                    task_id=task_id,
                    expected_control_revision=submitted.structuredContent["control_revision"],
                )
                return await session.call_tool("run_segment", run)

    refused = asyncio.run(round_trip())

    assert refused.isError is True
    assert refused.structuredContent["outcome"] == "error"
    assert refused.structuredContent["error"]["code"] == "SCOPE_DENIED"
    assert refused.structuredContent["error"]["side_effect_state"] == "not_started"
    codes = [item["code"] for item in refused.structuredContent["error"]["details"]]
    assert "UNITY_WRITE_READ_ONLY_STAGE" in codes
