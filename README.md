# Agent 教学案例插件

通过本地 MCP 服务，让 Agent 宿主调用教学案例工具。当前原型以 Unity 为验证对象。

## 功能

- 执行预置 GUI 配方并读取 Unity 工程状态。现有案例包括创建方块、命名、保存与重开检查。
- 查询任务状态、执行结果和证据，导出已结束作业的 JSON 工作记录。
- 在本地执行多步配方，减少逐动作请求模型的次数。宿主模型用量由宿主计量。

## 环境

预构建服务面向 Windows x64。源码构建需要 Python 3.13、uv 和 PowerShell。真实 GUI 执行还需 Unity、Unity MCP、目标工程内的状态读取扩展、Tesseract OCR 及窗口标定。Unity 2022.3.62f3c1 已在开发机实测。

## 构建

在仓库根目录运行：

```powershell
uv sync --locked --extra gui --group dev
& ./scripts/build_package.ps1
uv run --locked python scripts/prepare_agent_delivery.py --out dist/agent-delivery
```

进入 `dist/agent-delivery`，将插件安装材料生成到新的本地目录：

```powershell
./setup.ps1 -OutputPath 'D:/AgentTeachingLocal'
```

## Agent 宿主适配

| 宿主                       | 接入方式                          | 当前验证状态                    |     |
| ------------------------ | ----------------------------- | ------------------------- | --- |
| Codex                    | 本地插件市场和 MCP                   | 已有开发机插件调用及 Unity 单案例实测记录。 |     |
| Google Antigravity       | 本地 stdio MCP 配置               | 已提供配置生成方式，客户端待实测。         |     |
| Claude Code              | 项目级 MCP 配置                    | 已提供配置生成方式，客户端待实测。         |     |
| DeepSeek Harness（DSH）    | `@deepseek-ai/dsh-mcp-client` | 已提供配置生成方式，本插件的真实案例待实测。    |     |
| WorkBuddy                | 本地 MCP 连接器                    | 可参考生成的通用 MCP 配置，客户端待实测。   |     |
| Cursor                   | 项目级 MCP 配置                    | 可参考生成的通用 MCP 配置，客户端待实测。   |     |
| 其他支持本地 stdio MCP 的 Agent | 按宿主配置格式接入                     | 提供通用配置参考，需逐个验证。           |     |

具体配置方法见[安装与环境说明](docs/agent-delivery.md)。仅列出有实测记录的功能；不同宿主对工具权限、超时和本地进程支持可能存在差异。

## 当前范围

Codex 加 Unity 的一个预置案例已有开发机实测记录。其他宿主和换机安装待验证。插件默认没有绑定 Unity 工程，真实 GUI 案例需要在接收方配置目标工程、连接器和标定。教学视频由项目组另行录制。开源许可证及第三方资源的分发条件尚待核对。

## 目录

- `src/teaching_platform` 包含 MCP 服务、执行与证据模块。
- `contracts` 保存工具契约和固定样例。
- `templates` 与 `src/teaching_platform/teaching/recipes` 保存任务模板及 GUI 配方。
- `scripts` 和 `docs` 包含构建安装脚本和使用说明。
