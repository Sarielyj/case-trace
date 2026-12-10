from __future__ import annotations

import asyncio
import json
import os
import sys
from functools import partial
from pathlib import Path
from typing import Any

import anyio
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from ..core.contracts import ContractRegistry, ContractValidationError
from ..core.instance import InstanceGuard
from ..core.service import FrameworkService, create_default_service
from .gui_runner import run_bound_recipe


class MCPBridge:
    read_only_tools = frozenset({"get_capabilities", "get_job", "get_evidence"})

    def __init__(self, service: FrameworkService, registry: ContractRegistry | None = None) -> None:
        self.service = service
        self.registry = registry or service.registry

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name=contract.name,
                description=contract.description,
                inputSchema=contract.input_schema,
                outputSchema=contract.output_schema,
                annotations=ToolAnnotations(
                    readOnlyHint=contract.name in self.read_only_tools,
                    idempotentHint=contract.name in self.read_only_tools,
                ),
            )
            for contract in (self.registry.tool_schema(name) for name in self.registry.tool_names)
        ]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        try:
            response = self.service.call_tool(name, arguments)
        except ContractValidationError as exc:
            return CallToolResult(
                content=[TextContent(type="text", text=str(exc))],
                isError=True,
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(response, ensure_ascii=False))],
            structuredContent=response,
            isError=response["outcome"] == "error",
        )


def create_mcp_server(service: FrameworkService) -> Server:
    bridge = MCPBridge(service)
    server = Server("ai-teaching-platform")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return bridge.list_tools()

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
        return bridge.call_tool(name, arguments)

    return server


async def serve_stdio(service: FrameworkService) -> None:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    server = create_mcp_server(service)
    async with stdio_server(
        stdin=anyio.wrap_file(sys.stdin),
        stdout=anyio.wrap_file(sys.stdout),
    ) as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="ai-teaching-platform",
                server_version="0.1.0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


def main() -> None:
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
    if getattr(sys, "frozen", False):
        data_root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "AI教学案例平台"
    else:
        data_root = bundle_root / ".local-data"
    database = Path(os.environ.get("AI_TEACHING_PLATFORM_DB", data_root / "framework.sqlite3"))
    lock_path = Path(os.environ.get("AI_TEACHING_PLATFORM_LOCK", data_root / "framework.lock"))
    gui_config = os.environ.get("AI_TEACHING_PLATFORM_GUI_CONFIG")
    recipe_runner = partial(run_bound_recipe, bundle_root, Path(gui_config)) if gui_config else None
    with InstanceGuard(lock_path):
        service = create_default_service(bundle_root, database, recipe_runner=recipe_runner)
        try:
            asyncio.run(serve_stdio(service))
        finally:
            service.close()


if __name__ == "__main__":
    main()
