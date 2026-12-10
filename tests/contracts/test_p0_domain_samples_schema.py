from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

from jsonschema import Draft202012Validator


def test_p0_domain_samples_match_the_declared_schema(project_root: Path):
    schema = json.loads((project_root / "contracts/p0-domain-samples.schema.json").read_text(encoding="utf-8"))
    data = json.loads((project_root / "contracts/p0-domain-samples.json").read_text(encoding="utf-8"))

    Draft202012Validator.check_schema(schema)
    assert list(Draft202012Validator(schema).iter_errors(data)) == []


def test_p0_domain_sample_schema_rejects_wrong_units_and_extra_core_fields(project_root: Path):
    schema = json.loads((project_root / "contracts/p0-domain-samples.schema.json").read_text(encoding="utf-8"))
    data = json.loads((project_root / "contracts/p0-domain-samples.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)

    wrong_unit = copy.deepcopy(data)
    wrong_unit["samples"][0]["domain_extension"]["transform"]["position"]["unit"] = "cm"
    extra_core_field = copy.deepcopy(data)
    extra_core_field["core_fields"].append("unity_object_id")

    assert not validator.is_valid(wrong_unit)
    assert not validator.is_valid(extra_core_field)


def test_p0_domain_sample_verifier_reports_schema_and_semantic_results(project_root: Path):
    result = subprocess.run(
        [sys.executable, "scripts/verify_p0_domain_samples.py"],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=True,
    )
    report = json.loads(result.stdout)

    assert report["result"] == "pass"
    assert report["json_schema_validation"] == "pass"
    assert report["real_software_validation"] == "not_run"
