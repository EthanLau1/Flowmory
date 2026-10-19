"""One reentrant transaction boundary for a Flowmory runtime root."""

from __future__ import annotations

import contextvars
import fcntl
import os
import stat
import threading
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

_LOCK = threading.RLock()
_HELD_FDS: contextvars.ContextVar[dict[str, int]] = contextvars.ContextVar(
    "flowmory_runtime_lock_fds", default={}
)
_CHILD_FD_ENV = "FLOWMORY_RUNTIME_GUARD_FD"
F = TypeVar("F", bound=Callable[..., Any])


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
def guard(root: str | Path) -> Iterator[None]:
    """Recover interrupted activation, then serialize this process and peers."""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    key = str(root)
    with _LOCK:
        held = _HELD_FDS.get()
        if key in held:
            yield
            return

        inherited = _inherited_fd(root)
        owns_fd = inherited is None
        fd = inherited if inherited is not None else os.open(
            root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            if owns_fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
            token = _HELD_FDS.set({**held, key: fd})
            try:
                # Keep recovery and ordinary operations under the same lock.
                from flowmory.restore_activation import recover

                recover(root)
                yield
            finally:
                _HELD_FDS.reset(token)
        finally:
            if owns_fd:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


def runtime_locked(function: F) -> F:
    """Serialize a public operation whose first argument is its runtime root."""

    @wraps(function)
    def wrapped(root: str | Path, *args: Any, **kwargs: Any) -> Any:
        with guard(root):
            return function(root, *args, **kwargs)

    return wrapped  # type: ignore[return-value]


def subprocess_options(root: str | Path) -> dict[str, Any]:
    """Pass a held root lock only to a child that operates on that same root."""
    fd = _HELD_FDS.get().get(str(Path(root).resolve()))
    if fd is None:
        return {}
    environment = os.environ.copy()
    environment[_CHILD_FD_ENV] = str(fd)
    return {"env": environment, "pass_fds": (fd,)}
