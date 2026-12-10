from __future__ import annotations

from pathlib import Path

from teaching_platform.connectors.base import ConnectionCandidate
from teaching_platform.connectors.manager import ConnectionManager


def test_manager_selects_highest_priority_healthy_compatible_candidate():
    manager = ConnectionManager(
        [
            ConnectionCandidate("sim-low", "simulation", "0.2", {"read"}, healthy=True, priority=1),
            ConnectionCandidate("sim-high", "simulation", "0.2", {"read", "write"}, healthy=True, priority=5),
            ConnectionCandidate("sim-dead", "simulation", "0.2", {"read", "write"}, healthy=False, priority=99),
        ]
    )

    selected, reasons = manager.select("simulation", "0.2", {"write"})

    assert selected.candidate_id == "sim-high"
    assert reasons["sim-dead"] == "unhealthy"


def test_manager_refuses_version_or_capability_mismatch():
    manager = ConnectionManager(
        [ConnectionCandidate("sim-v1", "simulation", "0.1", {"read"}, healthy=True, priority=1)]
    )

    selected, reasons = manager.select("simulation", "0.2", {"write"})

    assert selected is None
    assert reasons["sim-v1"] == "version_mismatch"


def test_manager_excludes_unauthorized_candidate_and_missing_error_documentation():
    manager = ConnectionManager(
        [
            ConnectionCandidate("sim-denied", "simulation", "0.2", {"write"}, healthy=True,
                                authorized=False, priority=10),
            ConnectionCandidate("sim-undocumented", "simulation", "0.2", {"write"}, healthy=True,
                                docs_valid=False, priority=9),
        ]
    )

    selected, reasons = manager.select("simulation", "0.2", {"write"})

    assert selected is None
    assert reasons["sim-denied"] == "permission_denied"
    assert reasons["sim-undocumented"] == "documentation_unavailable"


def test_manager_loads_only_documented_simulation_catalog(project_root: Path):
    manager = ConnectionManager.from_catalog(project_root / "connection_catalog")

    selected, reasons = manager.select("simulation", "0.2", {"simulate"})

    assert selected.candidate_id == "simulation.primary.v0"
    assert selected.source == "project_adapter"
    assert selected.credential_ref is None
    assert reasons[selected.candidate_id] == "eligible"
