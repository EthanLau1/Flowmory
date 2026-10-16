"""Bind a local data root to one trusted host user, never a browser input."""

import getpass
import json
import os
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
    path = root / SCOPE_PATH
    if path.is_symlink():
        raise ValueError("Memory owner marker must not be a symlink")
    if path.exists():
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("Memory owner marker is unreadable") from exc
        if not isinstance(record, dict) or record.get("owner_id") != owner or record.get("os_uid") != uid:
            raise ValueError("Memory data root belongs to a different user")
        return owner
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return ensure_user_scope(root, owner_id=owner)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema_version": 1, "owner_id": owner, "os_uid": uid}, handle)
            handle.write("\n")
    return owner
