"""验证宿主验收授权只覆盖本次合成夹具的最小工具集合。"""

import importlib.util
import json
from pathlib import Path


def load_runner():
    path = Path(__file__).resolve().parents[2] / "scripts/verify_p1a_codex_host.py"
    spec = importlib.util.spec_from_file_location("p1a_host_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_without_user_approval_no_tool_is_preapproved():
    runner = load_runner()
    options = runner.fixture_tool_policy(False)
    assert not any("approval_mode" in item for item in options)
    enabled = json.loads(options[1].split("=", 1)[1])
    assert "export_case" not in enabled
    assert "run_template" not in enabled


def test_approval_is_limited_to_four_fixture_writes():
    runner = load_runner()
    options = runner.fixture_tool_policy(True)
    overrides = [item for item in options if "approval_mode" in item]
    assert set(overrides) == {
        f'mcp_servers.p1a_acceptance.tools.{name}.approval_mode="approve"'
        for name in ("create_case", "submit_plan", "run_segment", "request_stop")
    }
    assert not any(item.startswith("approval_policy=") or "sandbox_mode=" in item for item in options)
