"""Bind a local data root to one trusted host user, never a browser input."""

import getpass
import json
import os
import stat
from pathlib import Path

SCOPE_PATH = Path("state/user-scope.json")


def ensure_user_scope(root: Path, *, owner_id: str | None = None, create: bool = False) -> str:
    root = root.resolve()
    uid = os.getuid() if hasattr(os, "getuid") else None
    owner = owner_id or os.environ.get("FLOWMORY_USER_ID") or f"local-user:{uid if uid is not None else getpass.getuser()}"
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 200:
        raise ValueError("Invalid local memory owner")
    if root.exists() and uid is not None and root.stat().st_uid != uid:
        raise ValueError("Memory data root belongs to another operating-system user")
    # Bind both reads and exclusive creation to the same no-follow state
    # descriptor. A later path replacement cannot redirect the marker to a host.
    from flowmory.publication import _directory

    try:
        directory = _directory(root, SCOPE_PATH.parent, create=create)
    except FileNotFoundError:
        return owner
    except OSError as exc:
        raise ValueError("Memory owner state directory is unreadable or redirected") from exc
    try:
        try:
            descriptor = os.open(SCOPE_PATH.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=directory)
        except FileNotFoundError:
            if not create:
                return owner
            try:
                descriptor = os.open(SCOPE_PATH.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                     0o600, dir_fd=directory)
            except FileExistsError:
                # A concurrent initializer may win; read its actual inode under
                # the original directory instead of following the path anew.
                descriptor = os.open(SCOPE_PATH.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                     dir_fd=directory)
            else:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump({"schema_version": 1, "owner_id": owner, "os_uid": uid}, handle)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.fsync(directory)
                return owner
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("Memory owner marker is unreadable")
            try:
                record = json.load(handle)
            except (OSError, ValueError) as exc:
                raise ValueError("Memory owner marker is unreadable") from exc
        if not isinstance(record, dict) or record.get("owner_id") != owner or record.get("os_uid") != uid:
            raise ValueError("Memory data root belongs to a different user")
        return owner
    except OSError as exc:
        raise ValueError("Memory owner marker must be a regular file, never a symlink") from exc
    finally:
        os.close(directory)
