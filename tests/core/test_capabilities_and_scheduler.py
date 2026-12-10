from __future__ import annotations

import pytest

from teaching_platform.core.capabilities import Capability, CapabilityRegistry
from teaching_platform.core.scheduler import SchedulerBusy, SingleActionScheduler


def test_capability_registry_matches_version_mode_and_permission():
    registry = CapabilityRegistry(
        [Capability("shape.increment", "image_layer", "0.2", frozenset({"simulate"}), authorized=True)]
    )

    supported, reason = registry.check("shape.increment", "image_layer", "0.2", {"simulate"})
    unsupported, mismatch = registry.check("shape.increment", "image_layer", "0.3", {"simulate"})

    assert supported is True and reason == "supported"
    assert unsupported is False and mismatch == "version_mismatch"


def test_scheduler_refuses_second_active_write_segment():
    scheduler = SingleActionScheduler()

    with scheduler.claim("job-001"):
        with pytest.raises(SchedulerBusy):
            with scheduler.claim("job-002"):
                pass

    assert scheduler.active_job_id is None
