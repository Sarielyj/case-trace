"""将现有 Windows MCP 构建产物整理成可供 Codex 安装的本地插件。"""

import argparse
import json
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "teaching-platform"
MARKETPLACE = "teaching-platform-local"
RUNTIME = "ai-teaching-platform-mcp"


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def package(source: Path, output: Path, data_dir: Path, gui_config: Path | None = None) -> None:
    if not (source / f"{RUNTIME}.exe").is_file() or not (source / "_internal").is_dir():
        raise ValueError("MCP 构建产物不完整，请先运行 scripts/build_package.ps1。")
    output.mkdir(parents=True, exist_ok=False)
    plugin_root = output / "plugins" / PLUGIN
    shutil.copytree(source, plugin_root / "runtime")
    write_json(
        plugin_root / ".codex-plugin" / "plugin.json",
        {
            "name": PLUGIN,
            "version": "0.1.0",
            "description": "通过 Agent 执行教学案例，核验工程状态并读取步骤证据。",
            "requires_local_executor": True,
            "mcpServers": "./.mcp.json",
        },
    )
    server = {
        "command": str(plugin_root / "runtime" / f"{RUNTIME}.exe"),
        "env": {
            "AI_TEACHING_PLATFORM_DB": str(data_dir / "framework.sqlite3"),
            "AI_TEACHING_PLATFORM_LOCK": str(data_dir / "framework.lock"),
        },
    }
    if gui_config is not None:
        server["env"]["AI_TEACHING_PLATFORM_GUI_CONFIG"] = str(gui_config.resolve(strict=True))
        gui_settings = json.loads(gui_config.read_text(encoding="utf-8-sig"))
        if tesseract := gui_settings.get("tesseract"):
            server["env"]["TESSERACT_CMD"] = str(Path(tesseract).resolve(strict=True))
    write_json(
        plugin_root / ".mcp.json",
        {"mcpServers": {PLUGIN: server}},
    )
    host_configs = output / "host-configs"
    stdio_config = {"mcpServers": {PLUGIN: {"type": "stdio", **server}}}
    for filename in ("workbuddy.mcp.json", "claude-code.mcp.json"):
        write_json(host_configs / filename, stdio_config)
    for filename in ("cursor.mcp.json", "generic.mcp.json"):
        write_json(host_configs / filename, {"mcpServers": {PLUGIN: server}})
    # YAML 支持 JSON 流式对象，复用相同路径及引号转义。
    dsh_config = {"serverName": PLUGIN, "transport": "stdio", **server}
    (host_configs / "deepseek-harness-entry.yaml").write_text(
        "- id: mcp-teaching-platform\n"
        "  name: '@deepseek-ai/dsh-mcp-client'\n"
        f"  config: {json.dumps(dsh_config, ensure_ascii=False)}\n",
        encoding="utf-8",
    )
    write_json(
        output / ".agents" / "plugins" / "marketplace.json",
        {
            "name": MARKETPLACE,
            "plugins": [{
                "name": PLUGIN,
                "source": {"source": "local", "path": f"./plugins/{PLUGIN}"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Productivity",
            }],
        },
    )
    shutil.copyfile(ROOT / "docs" / "agent-plugin.md", output / "README.md")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist" / "teaching-platform-agent")
    local_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    parser.add_argument("--data-dir", type=Path, default=local_data / "TeachingPlatformAgent")
    parser.add_argument("--gui-config", type=Path, help="显式绑定本机 Unity 工程和标定的 JSON 文件")
    args = parser.parse_args()
    try:
        package(ROOT / "dist" / RUNTIME, args.out.resolve(), args.data_dir.resolve(), args.gui_config)
    except (OSError, ValueError) as error:
        parser.exit(1, f"插件打包失败：{error}\n")
    print(args.out.resolve())


if __name__ == "__main__":
    main()
