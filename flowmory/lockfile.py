"""Process locks for ingestion and legacy cycle writes.

Both markers use exclusive creation. Only the ingest lock can expire while
its owner is alive. A cycle lock remains held until its owner exits.
"""

from __future__ import annotations

import json
import os
import time
from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LockInfo:
    pid: int
    acquired_at: float
    stale_after: int


@dataclass(frozen=True)
class LockResult:
    acquired: bool
    info: LockInfo | None
    existing: LockInfo | None
    error: str | None = None


_cycle_lock_depth: ContextVar[int] = ContextVar("flowmory_cycle_lock_depth", default=0)


def _lock_dir(root: Path) -> Path:
    return (root / "state" / "locks").resolve()


def lock_path(root: Path) -> Path:
    return _lock_dir(root) / "ingest.lock"


def cycle_lock_path(root: Path) -> Path:
    return _lock_dir(root) / "cycle.lock"


def _read_lock(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _is_stale(data: dict, *, now: float) -> bool:
    stale_after = int(data.get("stale_after", 1800))
    acquired_at = float(data.get("acquired_at", 0))
    return (now - acquired_at) > stale_after


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def try_acquire(root: Path, *, stale_after: int = 1800) -> LockResult:
    """Atomically try to acquire the ingest lock."""
    return _acquire(lock_path(root), "ingest", stale_after)


def try_acquire_cycle(root: Path, *, stale_after: int = 86400) -> LockResult:
    """Atomically try to acquire the legacy cycle lock."""
    return _acquire(cycle_lock_path(root), "cycle", stale_after)


def _acquire(path: Path, kind: str, stale_after: int) -> LockResult:
    cycle = kind == "cycle"
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for _ in range(2):
        info = LockInfo(pid=os.getpid(), acquired_at=now, stale_after=stale_after)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            data = _read_lock(path)
            if data is None:
                # A writer may still be filling in the marker.
                return LockResult(acquired=False, info=None, existing=None)
            pid = int(data.get("pid", 0))
            if cycle and not _pid_alive(pid):
                path.unlink(missing_ok=True)
                continue
            existing = LockInfo(
                pid=pid,
                acquired_at=float(data.get("acquired_at", now)),
                stale_after=int(data.get("stale_after", stale_after)),
            )
            if cycle or (_pid_alive(pid) and not _is_stale(data, now=now)):
                return LockResult(acquired=False, info=None, existing=existing)
            path.unlink(missing_ok=True)
            continue
        except OSError as exc:
            error = f"cycle lock open failed: {exc}" if cycle else None
            return LockResult(acquired=False, info=None, existing=None, error=error)

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "pid": info.pid,
                        "acquired_at": info.acquired_at,
                        "stale_after": info.stale_after,
                        "kind": kind,
                    },
                    handle,
                    ensure_ascii=False,
                )
        except OSError as exc:
            path.unlink(missing_ok=True)
            error = f"cycle lock write failed: {exc}" if cycle else None
            return LockResult(acquired=False, info=None, existing=None, error=error)
        return LockResult(acquired=True, info=info, existing=None)
    error = "cycle lock unavailable after stale-marker recovery" if cycle else None
    return LockResult(acquired=False, info=None, existing=None, error=error)


def release(root: Path) -> bool:
    return _release_owned(lock_path(root))


def release_cycle(root: Path) -> bool:
    return _release_owned(cycle_lock_path(root))


def _release_owned(path: Path) -> bool:
    data = _read_lock(path)
    if data is None or int(data.get("pid", 0)) != os.getpid():
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


class LockBusyError(RuntimeError):
    def __init__(self, info: LockInfo | None):
        super().__init__(f"ingest lock held by pid={info.pid if info else '?'}")
        self.info = info


class CycleLockBusyError(RuntimeError):
    def __init__(self, info: LockInfo | None, error: str | None = None):
        super().__init__(error or f"cycle lock held by pid={info.pid if info else '?'}")
        self.info = info
        self.error = error


@contextmanager
def ingest_lock(root: Path, *, stale_after: int = 1800):
    """Context manager that raises :class:`LockBusyError` if not acquired."""

    result = try_acquire(root, stale_after=stale_after)
    if not result.acquired:
        raise LockBusyError(result.existing)
    try:
        yield result.info
    finally:
        release(root)


@contextmanager
def cycle_lock(root: Path, *, stale_after: int = 86400):
    """Guard all writes performed by one supervisor cycle."""

    depth = _cycle_lock_depth.get()
    if depth:
        token = _cycle_lock_depth.set(depth + 1)
        try:
            yield None
        finally:
            _cycle_lock_depth.reset(token)
        return

    result = try_acquire_cycle(root, stale_after=stale_after)
    if not result.acquired:
        raise CycleLockBusyError(result.existing, result.error)
    token = _cycle_lock_depth.set(1)
    try:
        yield result.info
    finally:
        _cycle_lock_depth.reset(token)
        release_cycle(root)


__all__ = [
    "LockBusyError",
    "CycleLockBusyError",
    "LockInfo",
    "LockResult",
    "cycle_lock",
    "cycle_lock_path",
    "ingest_lock",
    "lock_path",
    "release_cycle",
    "release",
    "try_acquire_cycle",
    "try_acquire",
]
