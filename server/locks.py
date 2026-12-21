"""Cross-process per-page exclusive locks: ``<locks_dir>/<page_id>.lock``.

Uses ``msvcrt.locking`` on byte 0 of the lock file. Windows releases the lock when the
handle closes, including when the holding process dies.
"""

from __future__ import annotations

import msvcrt
import os
import random
import time
from pathlib import Path
from typing import Optional

from .store import normalize_page_id

DEFAULT_TIMEOUT_SEC = 30.0
POLL_MIN_SEC = 0.05
POLL_MAX_SEC = 0.2


class LockTimeoutError(Exception):
    def __init__(self, page_id: str, timeout_sec: float):
        super().__init__(f"LOCK_TIMEOUT: page {page_id} is being edited by another writer "
                         f"(waited {timeout_sec:.1f}s); retry shortly.")
        self.page_id = page_id
        self.timeout_sec = timeout_sec


class PageLock:
    def __init__(self, locks_dir: os.PathLike | str, page_id: str, timeout_sec: float = DEFAULT_TIMEOUT_SEC):
        self.page_id = normalize_page_id(page_id)
        self.path = Path(locks_dir) / f"{self.page_id}.lock"
        self.timeout_sec = timeout_sec
        self._fd: Optional[int] = None

    @property
    def locked(self) -> bool:
        return self._fd is not None

    def _try_lock(self, fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def acquire(self) -> "PageLock":
        if self._fd is not None:
            raise RuntimeError(f"PageLock for {self.page_id} is already held by this object")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        try:
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b"\0")
                except OSError:
                    pass  # another process created and locked the byte first
            deadline = time.monotonic() + self.timeout_sec
            while not self._try_lock(fd):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockTimeoutError(self.page_id, self.timeout_sec)
                time.sleep(min(remaining, random.uniform(POLL_MIN_SEC, POLL_MAX_SEC)))
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def __enter__(self) -> "PageLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()
