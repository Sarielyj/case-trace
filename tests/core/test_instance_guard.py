from __future__ import annotations

import os
import subprocess
import sys

import pytest

from teaching_platform.core.instance import InstanceAlreadyRunning, InstanceGuard


def test_second_framework_process_cannot_claim_same_instance_path(tmp_path):
    lock_path = tmp_path / "framework.lock"
    first = InstanceGuard(lock_path)
    second = InstanceGuard(lock_path)
    first.acquire()

    try:
        with pytest.raises(InstanceAlreadyRunning):
            second.acquire()
    finally:
        first.release()

    second.acquire()
    second.release()


def test_operating_system_lock_blocks_another_process(tmp_path):
    lock_path = tmp_path / "cross-process.lock"
    guard = InstanceGuard(lock_path)
    guard.acquire()
    code = (
        "from teaching_platform.core.instance import InstanceAlreadyRunning, InstanceGuard; "
        f"guard=InstanceGuard({str(lock_path)!r}); "
        "\ntry:\n guard.acquire()\nexcept InstanceAlreadyRunning:\n print('blocked')\nelse:\n print('acquired')\n guard.release()"
    )

    try:
        result = subprocess.run(
            [sys.executable, "-c", code],
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    finally:
        guard.release()

    assert result.returncode == 0
    assert result.stdout.strip() == "blocked"
