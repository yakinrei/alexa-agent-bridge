"""Cross-platform single-instance file lock for Alexa Agent Bridge.

Prevents two server.py processes from binding the same task ledger (tasks.db)
and accidentally running concurrent tasks for the same project.
Zero external dependencies (msvcrt on Windows, fcntl on POSIX).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TextIO


class InstanceLockError(RuntimeError):
    """Raised when another bridge server instance already holds the lock."""


class InstanceLock:
    """Exclusive OS-level non-blocking file lock."""

    def __init__(self, lock_path: Path | str) -> None:
        self.lock_path = Path(lock_path)
        self._fh: TextIO | None = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def acquire(self) -> None:
        if self._fh is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            self._fh = fh
        except OSError as exc:
            try:
                fh.close()
            except OSError:
                pass
            raise InstanceLockError(
                f"Another Alexa Agent Bridge instance is already running (lock held: {self.lock_path})."
            ) from exc

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> InstanceLock:
        self.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()
