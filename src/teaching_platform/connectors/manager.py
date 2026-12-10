from __future__ import annotations

import json
from pathlib import Path

from .base import ConnectionCandidate


class ConnectionManager:
    def __init__(self, candidates: list[ConnectionCandidate] | None = None) -> None:
        self._candidates = list(candidates or [])

    @classmethod
    def from_catalog(cls, catalog_path: str | Path) -> ConnectionManager:
        path = Path(catalog_path)
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
        candidates = []
        for file_path in files:
            catalog = json.loads(file_path.read_text(encoding="utf-8"))
            for item in catalog["candidates"]:
                candidates.append(
                    ConnectionCandidate(
                        candidate_id=item["candidate_id"],
                        app_family=item["app_family"],
                        version=item["version"],
                        capabilities=frozenset(item["capabilities"]),
                        healthy=item["healthy"],
                        priority=item["priority"],
                        source=item["source"],
                        authorized=item["authorized"],
                        docs_valid=item["docs_valid"],
                        configuration=item["configuration"],
                        credential_ref=item["credential_ref"],
                    )
                )
        return cls(candidates)

    @property
    def candidates(self) -> tuple[ConnectionCandidate, ...]:
        return tuple(self._candidates)

    def register(self, candidate: ConnectionCandidate) -> None:
        if any(item.candidate_id == candidate.candidate_id for item in self._candidates):
            raise ValueError(f"连接候选已登记：{candidate.candidate_id}")
        self._candidates.append(candidate)

    def select(
        self,
        app_family: str,
        version: str,
        required_capabilities: set[str],
        *,
        only_candidate_id: str | None = None,
    ) -> tuple[ConnectionCandidate | None, dict[str, str]]:
        reasons: dict[str, str] = {}
        eligible: list[ConnectionCandidate] = []
        for candidate in self._candidates:
            if only_candidate_id is not None and candidate.candidate_id != only_candidate_id:
                reasons[candidate.candidate_id] = "not_requested"
            elif candidate.app_family != app_family:
                reasons[candidate.candidate_id] = "family_mismatch"
            elif candidate.version != version:
                reasons[candidate.candidate_id] = "version_mismatch"
            elif not candidate.authorized:
                reasons[candidate.candidate_id] = "permission_denied"
            elif not candidate.healthy:
                reasons[candidate.candidate_id] = "unhealthy"
            elif not candidate.docs_valid:
                reasons[candidate.candidate_id] = "documentation_unavailable"
            elif not required_capabilities.issubset(candidate.capabilities):
                reasons[candidate.candidate_id] = "capability_missing"
            else:
                eligible.append(candidate)
                reasons[candidate.candidate_id] = "eligible"
        eligible.sort(key=lambda item: (-item.priority, item.candidate_id))
        return (eligible[0] if eligible else None), reasons
