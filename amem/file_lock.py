"""Small cross-process file lock using only the Python standard library.

Windows uses ``msvcrt`` byte-range locks; other platforms use ``fcntl.flock``.
Locks are re-entrant per process and path, including through separate ``FileLock``
instances. A non-blocking context manager raises ``BlockingIOError`` on contention;
``acquire(blocking=False)`` instead returns ``False`` for callers that need it.
"""

from __future__ import annotations

import errno
import os
import threading
import time
from pathlib import Path

_IS_WINDOWS = os.name == "nt"
if _IS_WINDOWS:  # pragma: no cover - exercised on Windows
    import msvcrt
else:  # pragma: no cover - the alternative is exercised on Windows
    import fcntl


class _LockState:
    """State shared by all handles for one path in this process."""

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.guard = threading.RLock()
        self.fd: int | None = None
        self.depth = 0


_STATES: dict[str, _LockState] = {}


def _state_for(key: str) -> _LockState:
    state = _STATES.get(key)
    if state is None:
        # setdefault avoids two threads creating independent guards for one path.
        state = _STATES.setdefault(key, _LockState())
    elif state.pid != os.getpid():
        # A forked child must not inherit an RLock owned by a vanished thread or
        # treat the parent's descriptor as its own nested acquisition.
        state = _LockState()
        _STATES[key] = state
    return state


def _would_block(exc: OSError) -> bool:
    return (
        exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}
        or getattr(exc, "winerror", None) in {33, 36}  # LOCK_VIOLATION / DEADLOCK
    )


def _prepare_fd(fd: int) -> None:
    # msvcrt locks an existing byte range, whereas flock covers the whole file.
    # Never truncate: other processes may already have this lock file open.
    if os.fstat(fd).st_size == 0:
        os.write(fd, b"\0")
    os.lseek(fd, 0, os.SEEK_SET)


def _lock_windows(fd: int, blocking: bool) -> bool:  # pragma: no cover - native path is Windows-only
    while True:
        try:
            # Initializing a previously empty lock file can itself conflict with
            # another process's mandatory byte lock; treat that as contention.
            _prepare_fd(fd)
            # LK_LOCK retries for about ten seconds and then raises. Repeat it so
            # blocking=True really waits until acquisition rather than timing out.
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            msvcrt.locking(fd, mode, 1)
            return True
        except OSError as exc:
            if not _would_block(exc):
                raise
            if not blocking:
                return False
            time.sleep(0.05)


def _lock_fd(fd: int, blocking: bool) -> bool:
    if _IS_WINDOWS:  # pragma: no cover - exercised on Windows
        return _lock_windows(fd, blocking)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return True
    except OSError as exc:
        if not blocking and _would_block(exc):
            return False
        raise


def _unlock_fd(fd: int) -> None:
    if _IS_WINDOWS:  # pragma: no cover - exercised on Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """A re-entrant exclusive file lock with blocking and non-blocking modes."""

    def __init__(self, path: os.PathLike[str] | str, *, blocking: bool = True) -> None:
        expanded = os.path.expanduser(os.fspath(path))
        self.path = Path(expanded)
        self.blocking = blocking
        self._key = os.path.normcase(os.path.realpath(os.path.abspath(expanded)))
        self._state: _LockState | None = None
        self._depth = 0
        self._pid = os.getpid()

    @property
    def locked(self) -> bool:
        return self._pid == os.getpid() and self._depth > 0

    def _reset_after_fork(self) -> None:
        if self._pid != os.getpid():
            self._state = None
            self._depth = 0
            self._pid = os.getpid()

    def acquire(self, blocking: bool | None = None) -> bool:
        """Acquire the lock, returning ``False`` only for non-blocking contention."""
        self._reset_after_fork()
        wait = self.blocking if blocking is None else blocking
        state = self._state
        if state is None or state.pid != os.getpid():
            state = _state_for(self._key)
            self._state = state
        if not state.guard.acquire(wait):
            return False

        if state.fd is not None:
            state.depth += 1
            self._depth += 1
            return True

        fd = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
            acquired = _lock_fd(fd, wait)
        except BaseException:
            state.guard.release()
            if fd is not None:
                os.close(fd)
            raise
        if not acquired:
            os.close(fd)
            state.guard.release()
            return False

        state.fd = fd
        state.depth = 1
        self._depth += 1
        return True

    def release(self) -> None:
        """Release one nesting level; the OS lock drops at the outermost exit."""
        self._reset_after_fork()
        state = self._state
        if state is None or self._depth <= 0 or state.depth <= 0:
            raise RuntimeError(f"文件锁未持有：{self.path}")

        self._depth -= 1
        state.depth -= 1
        try:
            if state.depth == 0:
                fd = state.fd
                state.fd = None
                if fd is None:  # Defensive: do not leave the thread guard stuck.
                    raise RuntimeError(f"文件锁描述符丢失：{self.path}")
                try:
                    _unlock_fd(fd)
                finally:
                    os.close(fd)
        finally:
            state.guard.release()

    def __enter__(self) -> "FileLock":
        if not self.acquire():
            raise BlockingIOError(errno.EAGAIN, os.strerror(errno.EAGAIN), str(self.path))
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
