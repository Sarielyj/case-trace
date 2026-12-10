from __future__ import annotations

from .base import ConnectionCandidate


def simulation_primary_candidate() -> ConnectionCandidate:
    return ConnectionCandidate(
        candidate_id="simulation.primary.v0",
        app_family="simulation",
        version="0.2",
        capabilities=frozenset({"read", "write", "simulate"}),
        healthy=True,
        priority=100,
        source="project_adapter",
    )
