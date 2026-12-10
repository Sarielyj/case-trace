"""生成无本机工程绑定的 Agent 插件交付准备包。"""

import argparse
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    output = args.out.resolve()
    source = ROOT / "dist" / "ai-teaching-platform-mcp"
    if not (source / "ai-teaching-platform-mcp.exe").is_file():
        parser.error("请先构建 Windows MCP 运行时。")
    output.mkdir(parents=True, exist_ok=False)
    runtime = output / "runtime"
    shutil.copytree(source, runtime)
    catalogs = runtime / "_internal" / "connection_catalog"
    for path in catalogs.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        data["candidates"] = [
            candidate for candidate in data["candidates"]
            if candidate.get("source") == "simulation"
        ]
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    shutil.copyfile(ROOT / "scripts" / "setup_agent_delivery.ps1", output / "setup.ps1")
    shutil.copyfile(ROOT / "docs" / "agent-delivery.md", output / "README.md")
    print(output)


if __name__ == "__main__":
    main()
