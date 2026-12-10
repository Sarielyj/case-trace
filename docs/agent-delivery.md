# 安装与环境说明

## 准备环境

预构建 MCP 服务运行在 Windows x64。需要安装所选 Agent 宿主，并确保本地用户数据目录可写。从源码构建需要 Python 3.13、uv 和 PowerShell。

真实 Unity GUI 执行需要 Unity 2022.3.62f3c1、Unity MCP 服务、目标工程内的 TeachingPlatform 场景状态读取扩展、Tesseract OCR，以及按本机窗口布局制作的标定文件。使用独立工程副本。本仓库当前没有提供完整的 Unity 示例工程安装包。

## 构建和生成配置

在仓库根目录运行：

```powershell
uv sync --locked --extra gui --group dev
& ./scripts/build_package.ps1
uv run --locked python scripts/prepare_agent_delivery.py --out dist/agent-delivery
```

进入 `dist/agent-delivery`，选择一个尚不存在的目录：

```powershell
./setup.ps1 -OutputPath 'D:/AgentTeachingLocal'
```

配置包含接收方机器上的运行时路径。移动或换机后重新生成配置。

## 接入 Agent 宿主

| 宿主 | 配置方法 |
|---|---|
| Codex | 运行 `codex plugin marketplace add 'D:/AgentTeachingLocal'`，再运行 `codex plugin add teaching-platform@teaching-platform-local`。 |
| Google Antigravity | 将 `host-configs/antigravity.mcp.json` 的服务条目合并到该版本的 MCP 配置。 |
| Claude Code | 将 `host-configs/claude-code.mcp.json` 的服务条目合并到项目根目录的 `.mcp.json`。 |
| DeepSeek Harness | 将 `host-configs/deepseek-harness.patch.yml` 的 `insert` 条目合并到目标 profile 的 `cordis.patch.yml`，或作为额外 patch 使用。宿主需提供 `@deepseek-ai/dsh-mcp-client`。 |
| WorkBuddy | 在本地 MCP 连接器配置中，参考生成的 `generic.mcp.json` 填写命令和环境变量。 |
| Cursor | 将生成的 `generic.mcp.json` 中的服务条目合并到项目的 `.cursor/mcp.json`。 |
| 其他支持本地 stdio MCP 的 Agent | 根据宿主要求，把 `generic.mcp.json` 中的命令和环境变量填入宿主 MCP 配置。 |

合并时保留已有服务。Codex 有开发机调用与 Unity 单案例记录，Google Antigravity、Claude Code、DeepSeek Harness、WorkBuddy、Cursor 和其他宿主的本插件完整案例尚未验证。宿主默认共用数据目录和单实例锁，切换时需结束原服务。

## 配置 Unity GUI

先准备一个 JSON 配置，填写本机真实值：

```json
{
  "project_root": "D:/UnityProjects/TeachingCaseCopy",
  "calibration": "D:/UnityProjects/TeachingCaseCopy/calibration.json",
  "instance": "TeachingCaseCopy@实际实例标识",
  "window_title": "实际 Unity 窗口标题"
}
```

`calibration` 需要匹配当前编辑器窗口。生成宿主配置时可传入该文件：

```powershell
./setup.ps1 -OutputPath 'D:/AgentTeachingLocal' -GuiConfig 'D:/UnityProjects/TeachingCaseCopy/gui-config.json'
```

Tesseract 不在 PATH 时，在宿主服务环境中设置 `TESSERACT_CMD`。运行时的 `_internal/connection_catalog` 还需要登记 Unity MCP 连接候选。当前 GUI 脚本选用的候选 ID 为 `unity.p2.isolated`，要求配置实际地址、工程身份和读取能力。交付准备包默认清空连接候选，接收方连接模板与完整配置流程仍待补充。

## 使用与验收

在宿主会话中先查询 Unity 能力并确认目标实例，再执行已配置的案例。完成后检查工程对象和保存重开结果。插件可查询作业、读取事件并以 `work_record` 导出 JSON。

Codex 加 Unity 的预置案例已有开发机实测。跨宿主、换机和团队实录视频仍需分别验收。宿主额度无法获取时记为未知。
