from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import BinaryIO


class InstanceAlreadyRunning(RuntimeError):
    pass


_ACTIVE_LOCKS: set[str] = set()
_ACTIVE_LOCKS_GUARD = threading.Lock()


class InstanceGuard:
    """以操作系统文件锁保护单用户会话内的框架进程。"""

    def __init__(self, lock_path: str | Path) -> None:
        self.path = Path(lock_path)
        self._key = os.path.normcase(str(self.path.resolve()))
        self._file: BinaryIO | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _ACTIVE_LOCKS_GUARD:
            if self._key in _ACTIVE_LOCKS:
                raise InstanceAlreadyRunning("本地执行服务已在当前进程中运行。")
            _ACTIVE_LOCKS.add(self._key)
        handle = self.path.open("a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._file = handle
        except (OSError, BlockingIOError) as exc:
            handle.close()
            with _ACTIVE_LOCKS_GUARD:
                _ACTIVE_LOCKS.discard(self._key)
            raise InstanceAlreadyRunning("另一个本地执行服务已持有实例锁。") from exc

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            with _ACTIVE_LOCKS_GUARD:
                _ACTIVE_LOCKS.discard(self._key)

    def __enter__(self) -> InstanceGuard:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()
