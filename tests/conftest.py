from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from teaching_platform.core.contracts import ContractRegistry
from teaching_platform.core.service import FrameworkService
from teaching_platform.core.store import FrameworkStore
from teaching_platform.adapters.fake import FakeAdapter


@pytest.fixture(scope="session")
def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def registry(project_root: Path) -> ContractRegistry:
    return ContractRegistry.load(project_root)


@pytest.fixture
def fixed_cases(project_root: Path) -> dict:
    path = project_root / "contracts" / "v0.2" / "fixed-cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def sample_payload(fixed_cases):
    def get(case_id: str) -> dict:
        case = next(item for item in fixed_cases["schema_cases"] if item["case_id"] == case_id)
        return copy.deepcopy(case["instance"]["payload"])

    return get


@pytest.fixture
def service(project_root: Path, registry: ContractRegistry):
    adapter = FakeAdapter.from_project_samples(project_root)
    store = FrameworkStore(":memory:")
    service = FrameworkService(registry=registry, store=store, adapter=adapter)
    try:
        yield service
    finally:
        service.close()
