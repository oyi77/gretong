"""Advisory file lock shared by every JSON/encrypted store in ``store/``.

The gateway, relay and farmer can run as separate processes on the same home
directory.  Each of their state files is written atomically (temp file +
``os.replace``), so readers never see a torn file; this lock additionally
serialises read-modify-write cycles so two processes cannot lose each other's
updates.  It is re-entrant within a thread and also serialises threads of one
process through a registry of per-path locks.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_LOCAL = threading.local()


def _thread_lock(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _lock_fd(fd: int, timeout: float, lock_path: Path) -> None:
    deadline = time.monotonic() + max(0.1, timeout)
    if os.name == "nt":
        import msvcrt

        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for store lock {lock_path}")
                time.sleep(0.01)
    else:  # pragma: no cover - exercised on POSIX hosts
        import fcntl

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for store lock {lock_path}")
                time.sleep(0.01)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:  # pragma: no cover - exercised on POSIX hosts
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def exclusive(path: Path | str, timeout: float = 15.0) -> Iterator[None]:
    """Hold the process- and thread-wide exclusive lock for ``path``."""
    target = Path(path)
    key = os.path.normcase(str(target.resolve()))
    with _thread_lock(key):
        held = getattr(_LOCAL, "held", None)
        if held is None:
            held = set()
            _LOCAL.held = held
        if key in held:  # re-entrant acquisition by the same thread
            yield
            return
        lock_path = target.with_name(target.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock_fd(fd, timeout, lock_path)
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)
                try:
                    _unlock_fd(fd)
                except OSError:
                    pass
        finally:
            os.close(fd)
