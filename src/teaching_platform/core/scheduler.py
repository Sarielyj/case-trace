from __future__ import annotations

import threading
from contextlib import contextmanager
from collections.abc import Iterator


class SchedulerBusy(RuntimeError):
    pass


class SingleActionScheduler:
    """每个核心服务实例同一时刻只允许一个写入片段。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_job_id: str | None = None

    @property
    def active_job_id(self) -> str | None:
        return self._active_job_id

    @contextmanager
    def claim(self, job_id: str) -> Iterator[None]:
        if not self._lock.acquire(blocking=False):
            raise SchedulerBusy(f"当前写入片段尚未结束：{self._active_job_id or 'unknown'}")
        self._active_job_id = job_id
        try:
            yield
        finally:
            self._active_job_id = None
            self._lock.release()
