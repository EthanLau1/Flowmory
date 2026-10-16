"""Journaled local activation: recover interrupted directory swaps before serving APIs.

The gateway serializes requests through guard(). Other processes that write the
runtime must be stopped during activation. Each rename is atomic; the journal
makes the multi-directory operation recoverable after a process restart.
"""
import fcntl
import json
import os
import re
import shutil
import tempfile
import threading
from contextlib import contextmanager
from datetime import UTC, datetime

from flowmory import backup
from flowmory.user_scope import SCOPE_PATH, ensure_user_scope

_LOCK = threading.RLock()
_JOURNAL = ".restore-transaction.json"
_ITEMS = (*backup.SAFE_DIRS, backup.MANIFEST_FILENAME)
_LOCAL_STATE = ("state/wallet-auth.json", str(SCOPE_PATH), "state/demo-config.json", "state/vaults")


class RestoreActivationError(OSError):
    """Activation failed; the journal protects original data until rollback completes."""


class RestoreCommitUncertainError(RestoreActivationError):
    """Files were swapped, but the commit's durability could not be confirmed."""


def _safe(root, path):
    if path.is_symlink() or path.resolve() != root / path.relative_to(root):
        raise ValueError("Restore transaction path is unsafe")
    return path


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, value):
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def recover(root):
    """Idempotently roll back an uncommitted activation; never erase originals."""
    journal = _safe(root, root / _JOURNAL)
    if not journal.exists():
        return
    data = json.loads(journal.read_text())
    job_id = data.get("restore_job_id", "")
    if (not re.fullmatch(r"rst_[0-9a-f]{16}", job_id)
            or data.get("original") is None or set(data["original"]) != set(_ITEMS)
            or any(type(value) is not bool for value in data["original"].values())):
        raise ValueError("Restore journal is invalid; original data has been preserved")
    transaction = _safe(root, root / ".restore-transactions" / job_id)
    previous = _safe(root, transaction / "previous")
    if not data.get("committed"):
        for name in _ITEMS:
            old, active = _safe(root, previous / name), _safe(root, root / name)
            if old.exists():
                _remove(active)
                os.replace(old, active)
                _sync_directory(previous)
                _sync_directory(root)
            elif not data["original"][name]:
                _remove(active)
                _sync_directory(root)
        _remove(transaction / "activation.json")
        _write(transaction / "rollback.json", {"restore_job_id": job_id, "status": "rolled_back"})
    journal.unlink()
    _sync_directory(root)


@contextmanager
def guard(root):
    """Serialize gateway reads/writes and recover before identity/auth is read."""
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        # Lock the stable root inode; read-only APIs create no lock-file state.
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            recover(root)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def activate(root, staged, *, job_id, backup_id, manifest):
    """Call under guard after hash checks and explicit activation approval."""
    root = root.resolve()
    if not re.fullmatch(r"rst_[0-9a-f]{16}", job_id):
        raise ValueError("Invalid restore job")
    transaction = _safe(root, root / ".restore-transactions" / job_id)
    transaction.mkdir(parents=True, exist_ok=True, mode=0o700)
    transaction.parent.chmod(0o700)
    previous, incoming = transaction / "previous", transaction / "incoming"
    # Preparation has not modified active data; failed copies can be retried.
    _remove(incoming)
    incoming.mkdir(mode=0o700)
    previous.mkdir(exist_ok=True, mode=0o700)
    for name in _ITEMS:
        _safe(root, root / name)
        src = staged / name
        if src.is_dir():
            shutil.copytree(src, incoming / name)
        elif src.is_file():
            shutil.copy2(src, incoming / name)
    ensure_user_scope(root, create=True)
    target_config = None
    for name in _LOCAL_STATE:
        src, dest = _safe(root, root / name), incoming / name
        # Snapshot credentials/identities may never replace this machine's.
        _remove(dest)
        if src.is_dir():
            shutil.copytree(src, dest)
        elif src.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            if name == "state/demo-config.json":
                target_config = json.loads(src.read_text())
    # Freeze complete new trees on disk before the durable journal enables swaps.
    for path in incoming.rglob("*"):
        if path.is_file():
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
    for path in sorted((p for p in incoming.rglob("*") if p.is_dir()), reverse=True):
        _sync_directory(path)
    _sync_directory(incoming)
    _sync_directory(transaction)
    _sync_directory(transaction.parent)
    journal = {"restore_job_id": job_id, "committed": False,
               "original": {name: (root / name).exists() for name in _ITEMS}}
    _write(root / _JOURNAL, journal)
    try:
        for name in _ITEMS:
            active, old, new = root / name, previous / name, incoming / name
            if active.exists():
                os.replace(active, old)
                _sync_directory(root)
                _sync_directory(previous)
            if new.exists():
                os.replace(new, active)
                _sync_directory(incoming)
                _sync_directory(root)
        receipt = {"schema_version": 1, "restore_job_id": job_id,
                   "status": "awaiting_host_readback", "approved": True,
                   "data_root": str(root), "backup_id": backup_id, "manifest": manifest,
                   "activated_at": datetime.now(UTC).isoformat(),
                   "target_demo_config": target_config,
                   "files_restored": sum(not any(relative == local or relative.startswith(local + "/")
                       for local in _LOCAL_STATE) for relative in manifest["file_hashes"])}
        _write(transaction / "activation.json", receipt)
        _write(root / _JOURNAL, {**journal, "committed": True})
    except BaseException as exc:
        # SIGKILL bypasses this handler; the next guard() recovers from the journal.
        pending = root / _JOURNAL
        if pending.exists() and json.loads(pending.read_text()).get("committed"):
            raise RestoreCommitUncertainError(
                "Restore activation needs verification; commit durability was not confirmed. "
                "Original data remains in the transaction's previous directory."
            ) from exc
        try:
            recover(root)
        except Exception as rollback_error:
            raise RestoreActivationError("Restore interrupted; original data retained. Restart to retry rollback.") from rollback_error
        raise RestoreActivationError("Restore failed; original data was restored. Prepare a new restore.") from exc

    # The commit is durable. Cleanup failure leaves a committed journal for the
    # next request; it must never turn a committed restore into a false rollback.
    try:
        (root / _JOURNAL).unlink()
        _sync_directory(root)
    except OSError:
        pass
    return receipt
