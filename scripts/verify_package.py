from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def verify(executable: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="teaching-platform-package-") as temp:
        workdir = Path(temp)
        env = os.environ.copy()
        env["AI_TEACHING_PLATFORM_DB"] = str(workdir / "framework.sqlite3")
        env["AI_TEACHING_PLATFORM_LOCK"] = str(workdir / "framework.lock")
        server = StdioServerParameters(command=str(executable), args=[], env=env, cwd=workdir)
        stderr_path = workdir / "server.stderr.log"
        with stderr_path.open("w+", encoding="utf-8") as stderr_capture:
            async with stdio_client(server, errlog=stderr_capture) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    response = await session.call_tool(
                        "get_capabilities",
                        {"contract_version": "0.2", "request_id": "req_package_smoke", "app_family": "unity"},
                    )
                    catalog_path = Path(__file__).resolve().parents[1] / "contracts" / "v0.2" / "mcp-tool-catalog.json"
                    expected = {tool["name"] for tool in json.loads(catalog_path.read_text(encoding="utf-8"))["tools"]}
                    actual = {tool.name for tool in tools.tools}
                    if actual != expected:
                        raise RuntimeError(f"打包工具目录不一致，缺少 {sorted(expected - actual)}，多出 {sorted(actual - expected)}。")
                    if (response.structuredContent or {}).get("outcome") != "ok":
                        raise RuntimeError("打包后 MCP 工具发现或调用失败。")
            stderr_capture.flush()
            stderr_capture.seek(0)
            stderr_output = stderr_capture.read()
        if not (workdir / "framework.sqlite3").exists():
            raise RuntimeError("打包进程未在指定临时目录创建数据库。")
        if stderr_output:
            raise RuntimeError("打包进程退出时写入 stderr：\n" + stderr_output)
        exit_probe = subprocess.run(
            [str(executable)],
            input="",
            capture_output=True,
            text=True,
            timeout=20,
            cwd=workdir,
            env=env,
        )
        if exit_probe.returncode != 0 or exit_probe.stderr:
            raise RuntimeError(
                f"无客户端连接时的收尾检查失败，退出码={exit_probe.returncode}：\n{exit_probe.stderr}"
            )
        print(f"stdio MCP 验证通过：发现 {len(tools.tools)} 个工具，调用 get_capabilities 成功。")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("用法：uv run python scripts/verify_package.py <MCP 可执行文件>")
    executable = Path(sys.argv[1]).resolve()
    if not executable.is_file():
        raise SystemExit(f"找不到 MCP 可执行文件：{executable}")
    asyncio.run(verify(executable))


if __name__ == "__main__":
    main()
