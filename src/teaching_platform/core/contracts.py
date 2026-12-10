from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError


class ContractValidationError(ValueError):
    def __init__(self, message: str, *, path: str = "") -> None:
        super().__init__(message)
        self.path = path


@dataclass(frozen=True)
class ToolContract:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]


@dataclass(frozen=True)
class FixedCaseReport:
    schema_total: int
    schema_matched: int
    internal_total: int
    internal_matched: int
    unexpected: tuple[str, ...]


class ContractRegistry:
    def __init__(
        self,
        bundle_schema: dict[str, Any],
        tools: list[ToolContract],
        fixed_cases: dict[str, Any],
    ) -> None:
        self.bundle_schema = bundle_schema
        self._tools = {tool.name: tool for tool in tools}
        self.fixed_cases = fixed_cases

    @classmethod
    def load(cls, project_root: Path | str) -> ContractRegistry:
        root = Path(project_root)
        contract_dir = root / "contracts" / "v0.2"
        bundle = cls._read_json(contract_dir / "contract-bundle.schema.json")
        catalog = cls._read_json(contract_dir / "mcp-tool-catalog.json")
        cases = cls._read_json(contract_dir / "fixed-cases.json")
        Draft202012Validator.check_schema(bundle)
        tools = [
            ToolContract(
                name=item["name"],
                description=item["description"],
                input_schema=item["inputSchema"],
                output_schema=item["outputSchema"],
            )
            for item in catalog["tools"]
        ]
        for tool in tools:
            Draft202012Validator.check_schema(tool.input_schema)
            Draft202012Validator.check_schema(tool.output_schema)
        return cls(bundle, tools, cases)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(self._tools)

    def tool_schema(self, name: str) -> ToolContract:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise ContractValidationError(f"未知工具：{name}") from exc

    def validate_tool_request(self, name: str, value: Any) -> None:
        self._validate(self.tool_schema(name).input_schema, value)

    def validate_tool_response(self, name: str, value: Any) -> None:
        self._validate(self.tool_schema(name).output_schema, value)

    @staticmethod
    def _validate(schema: dict[str, Any], value: Any) -> None:
        errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda error: list(error.absolute_path))
        if errors:
            first = errors[0]
            path = ".".join(str(part) for part in first.absolute_path)
            prefix = f"{path}: " if path else ""
            raise ContractValidationError(prefix + first.message, path=path)

    def validate_fixed_cases(self) -> FixedCaseReport:
        unexpected: list[str] = []
        schema_matched = 0
        for case in self.fixed_cases["schema_cases"]:
            envelope = case["instance"]
            tool = self._tools[envelope["tool"]]
            schema = tool.input_schema if envelope["direction"] == "request" else tool.output_schema
            accepted = not list(Draft202012Validator(schema).iter_errors(envelope["payload"]))
            if accepted == case["expected_valid"]:
                schema_matched += 1
            else:
                unexpected.append(case["case_id"])

        internal_matched = 0
        defs = self.bundle_schema["$defs"]
        for case in self.fixed_cases["internal_cases"]:
            schema = {
                "$schema": self.bundle_schema["$schema"],
                "$ref": f"#/$defs/{case['target_def']}",
                "$defs": defs,
            }
            accepted = not list(Draft202012Validator(schema).iter_errors(case["instance"]))
            if accepted == case["expected_valid"]:
                internal_matched += 1
            else:
                unexpected.append(case["case_id"])

        return FixedCaseReport(
            schema_total=len(self.fixed_cases["schema_cases"]),
            schema_matched=schema_matched,
            internal_total=len(self.fixed_cases["internal_cases"]),
            internal_matched=internal_matched,
            unexpected=tuple(unexpected),
        )
