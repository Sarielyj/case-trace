# 接口基线 0.2：离线校验附件

本目录为设计附件，未包含运行中的 MCP Server、软件控制或录制程序。主说明见[Schema 深化设计](../../docs/02-接口与验证/接口Schema与固定样例深化设计_2026-11-11.md)。

- contract-bundle.schema.json：离线包装与 58 个具名类型。
- mcp-tool-catalog.json：8 个工具分别可取用的 inputSchema／outputSchema。
- fixed-cases.json：46 个结构样例和 9 个待测业务语义场景。
- validation-result.json：离线结构校验记录；其中语义场景计数只表示该离线脚本未执行语义场景。
- compatibility-and-recording-profile.json：候选配置，实测与最终选择仍为 null。

0.2 仍为草案。本轮在 bundle 的 `Action.oneOf` 与 `submit_plan.inputSchema.$defs.Action` 同步追加四个显式 `synthetic` 动作：`synthetic.three_d.position.set`、`synthetic.two_d.rectangle.resize`、`synthetic.image.layer.opacity.set`、`synthetic.timeline.duration.set`；保留六个现有 Unity 动作。新增动作严格限制字段、单位及取值，契约允许的动作仍须由适配器明确实现才可执行。

独立预期后态见 [`../p1a-domain-simulation-cases.json`](../p1a-domain-simulation-cases.json)，原始样例见 [`../p0-domain-samples.json`](../p0-domain-samples.json)。四领域已贯穿共享核心与真实 stdio MCP，完整后态与独立 fixture 相等，并读回七阶段事件和教学 `evidence_refs`；报告保持 `needs_review`，录制保持 `not_started`。MCP 隔离测试使用不含 `samples/` Unity 工程资源的临时运行根目录。SQLite 跨进程恢复只采用已完成作业的合成 `after` 观察，未知／未完成作业不会被还原成确定状态。主代理截至 2026-11-12 的全量 `uv run --locked pytest -q` 为 119 passed；本轮语义与故障定向复验为 89 passed，SEM01—SEM09 标记为 `passed_synthetic`。详见 [P1A 四领域闭环验证](../../docs/02-接口与验证/P1A四领域闭环验证_2026-11-12.md) 和 [P1A 语义与故障定向复验](../../docs/02-接口与验证/P1A语义与故障定向复验_2026-11-12.md)。这些结果证明合成数据与协议闭环；平台尚无 Unity 真实适配器，不证明真实软件动作、录像或阶段验收通过。

在已经具备 Python 与 jsonschema 的环境中，可从本目录运行以下 PowerShell；命令仅校验文件，不安装依赖、不启动服务、不输入键鼠。若依赖缺失，先按开发环境检查规则处理。

```powershell
$checkScript = @'
import json
import pathlib
import sys
from jsonschema import Draft202012Validator

root = pathlib.Path.cwd()
schema = json.loads((root / "contract-bundle.schema.json").read_text(encoding="utf-8"))
cases = json.loads((root / "fixed-cases.json").read_text(encoding="utf-8"))
catalog = json.loads((root / "mcp-tool-catalog.json").read_text(encoding="utf-8"))
Draft202012Validator.check_schema(schema)
failures = []
for case in cases["schema_cases"]:
    actual = Draft202012Validator(schema).is_valid(case["instance"])
    if actual != case["expected_valid"]:
        failures.append(case["case_id"])
for case in cases["internal_cases"]:
    target = {"$schema": schema["$schema"], "$ref": "#/$defs/" + case["target_def"], "$defs": schema["$defs"]}
    actual = Draft202012Validator(target).is_valid(case["instance"])
    if actual != case["expected_valid"]:
        failures.append(case["case_id"])
by_name = {tool["name"]: tool for tool in catalog["tools"]}
for tool in catalog["tools"]:
    Draft202012Validator.check_schema(tool["inputSchema"])
    Draft202012Validator.check_schema(tool["outputSchema"])
for case in cases["schema_cases"]:
    item = case["instance"]
    key = "inputSchema" if item["direction"] == "request" else "outputSchema"
    actual = Draft202012Validator(by_name[item["tool"]][key]).is_valid(item["payload"])
    if actual != case["expected_valid"]:
        failures.append("standalone:" + case["case_id"])
print(json.dumps({"structure_cases": 46, "standalone_cases": 34, "failures": failures, "semantic_scenarios_executed": 0}))
sys.exit(bool(failures))
'@
python -c $checkScript
```

预期退出码为 0，failures 为空。该离线脚本仍会输出 `semantic_scenarios_executed=0`，因为它只校验结构样例；2026-11-12 的独立 P1A 定向测试已运行 SEM01—SEM09。测试边界与剩余未验证项见 [P1A 语义与故障定向复验](../../docs/02-接口与验证/P1A语义与故障定向复验_2026-11-12.md)。
