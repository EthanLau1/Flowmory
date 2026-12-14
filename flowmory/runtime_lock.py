"""One reentrant transaction boundary for a Flowmory runtime root."""

from __future__ import annotations

import contextvars
import errno
import fcntl
import os
import stat
import threading
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

LOCK_TIMEOUT_SECONDS = 5.0


class RuntimeBusyError(TimeoutError):
    """The runtime remains locked; callers must not perform an unlocked fallback."""


class RestorePendingError(RuntimeBusyError):
    """A read-only operation cannot recover an interrupted restore."""


_LOCK = threading.RLock()
_HELD_FDS: contextvars.ContextVar[dict[str, int]] = contextvars.ContextVar(
    "flowmory_runtime_lock_fds", default={}
)
_READ_ONLY_HELD: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "flowmory_read_only_roots", default=frozenset()
)
_CHILD_FD_ENV = "FLOWMORY_RUNTIME_GUARD_FD"
_WAIT_TIMING: contextvars.ContextVar[dict | None] = contextvars.ContextVar('flowmory_lock_wait_timing', default=None)
F = TypeVar("F", bound=Callable[..., Any])


@contextmanager
def measure_lock_wait() -> Iterator[dict]:
    """Producer-local acquisition time; no files or native host operations."""
    measured = {'lock_wait_ms': 0.0}
    token = _WAIT_TIMING.set(measured)
    try:
        yield measured
    finally:
        _WAIT_TIMING.reset(token)


def _record_wait(started: float) -> None:
    measured = _WAIT_TIMING.get()
    if measured is not None:
        measured['lock_wait_ms'] += max(0., time.monotonic() - started) * 1000


def _inherited_fd(root: Path) -> int | None:
    raw = os.environ.get(_CHILD_FD_ENV)
    if raw is None:
        return None
    try:
        fd = int(raw)
        descriptor = os.fstat(fd)
        directory = root.stat()
    except (ValueError, OSError):
        return None
    if stat.S_ISDIR(descriptor.st_mode) and (descriptor.st_dev, descriptor.st_ino) == (
        directory.st_dev,
        directory.st_ino,
    ):
        return fd
    return None


@contextmanager
def guard(
    root: str | Path,
    *,
    read_only: bool = False,
    timeout: float | None = None,
    acquire_deadline: float | None = None,
    recover_pending: bool = True,
) -> Iterator[None]:
    """Acquire the runtime boundary. Opting out of recovery also requires an existing root."""
    from flowmory.harvest import canonical_data_root

    root = canonical_data_root(Path(root))
    key = str(root)
    wait_started = time.monotonic()
    wait_recorded = False
    effective_timeout = LOCK_TIMEOUT_SECONDS if timeout is None else max(0.01, float(timeout))
    if acquire_deadline is not None:
        # A caller with a process-wide deadline may have already spent most
        # of its time on startup and input. Still allow an immediate try.
        effective_timeout = min(effective_timeout, max(0.0, acquire_deadline - wait_started))
    deadline = wait_started + effective_timeout
    busy = f"Runtime busy: lock acquisition timed out after {effective_timeout:g} seconds"
    if not _LOCK.acquire(timeout=max(0.0, deadline - time.monotonic())):
        _record_wait(wait_started)
        raise RuntimeBusyError(busy)
    try:
        if not read_only and recover_pending:
            root.mkdir(parents=True, exist_ok=True)
        held = _HELD_FDS.get()
        if key in held:
            if key in _READ_ONLY_HELD.get() and not read_only:
                raise RuntimeBusyError("Read-only transaction cannot be upgraded to a writer")
            _record_wait(wait_started)
            wait_recorded = True
            yield
            return

        inherited = _inherited_fd(root)
        owns_fd = inherited is None
        fd = inherited if inherited is not None else os.open(
            root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        acquired = False
        try:
            if owns_fd:
                while True:
                    try:
                        fcntl.flock(fd, (fcntl.LOCK_SH if read_only else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError as exc:
                        if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                            raise
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise RuntimeBusyError(busy) from exc
                        time.sleep(min(0.025, remaining))
            _record_wait(wait_started)
            wait_recorded = True
            token = _HELD_FDS.set({**held, key: fd})
            read_token = _READ_ONLY_HELD.set(_READ_ONLY_HELD.get() | {key} if read_only else _READ_ONLY_HELD.get())
            try:
                # Keep recovery and ordinary operations under the same lock.
                from flowmory.restore_activation import recover

                if read_only or not recover_pending:
                    if os.path.lexists(root / ".restore-transaction.json"):
                        raise RestorePendingError("Restore recovery pending; request cannot repair it")
                else:
                    recover(root)
                yield
            finally:
                _READ_ONLY_HELD.reset(read_token)
                _HELD_FDS.reset(token)
        finally:
            if owns_fd:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
    finally:
        if not wait_recorded:
            _record_wait(wait_started)
        _LOCK.release()


def runtime_locked(function: F) -> F:
    """Serialize a public operation whose first argument is its runtime root."""

    @wraps(function)
    def wrapped(root: str | Path, *args: Any, **kwargs: Any) -> Any:
        with guard(root):
            return function(root, *args, **kwargs)

    return wrapped  # type: ignore[return-value]


def runtime_read_locked(function: F | None = None, *, timeout: float | None = None) -> Any:
    """Read-only guard adapted from LWM; never create a root or recover state."""
    def decorate(fn: F) -> F:
        @wraps(fn)
        def wrapped(root: str | Path, *args: Any, **kwargs: Any) -> Any:
            with guard(root, read_only=True, timeout=timeout):
                return fn(root, *args, **kwargs)
        return wrapped  # type: ignore[return-value]
    if function is not None:
        return decorate(function)
    return decorate


def subprocess_options(root: str | Path) -> dict[str, Any]:
    """Pass a held root lock only to a child that operates on that same root."""
    from flowmory.harvest import canonical_data_root

    fd = _HELD_FDS.get().get(str(canonical_data_root(Path(root))))
    if fd is None:
        return {}
    environment = os.environ.copy()
    environment[_CHILD_FD_ENV] = str(fd)
    return {"env": environment, "pass_fds": (fd,)}
