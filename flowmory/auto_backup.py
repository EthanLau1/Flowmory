"""Scheduled automatic local encrypted backup with fail-closed Keychain gating and safe pruning.

Security contract:
- Default OFF until explicitly enabled by the user.
- Requires an initialized, recovery-verified vault AND macOS Keychain availability;
  never falls back to plaintext or local key files (fails closed with clear status).
- Skips duplicate snapshots when the workspace content hash is unchanged.
- Retention pruning ONLY removes older `trigger == "scheduled"` backups and never
  deletes manual backups or the last remaining backup.
- Local policy/status files are excluded from backup bundles so restoring onto a
  new machine never silently activates an old machine's schedule.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import secrets
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flowmory import backup, key_store
from flowmory.runtime_lock import guard

AUTO_BACKUP_POLICY_PATH = Path("state/auto-backup-policy.json")
AUTO_BACKUP_STATUS_PATH = Path("state/auto-backup-status.json")
_BACKUP_INDEX_PATH = backup.BACKUP_INDEX

ALLOWED_INTERVAL_HOURS: tuple[int, ...] = (6, 24, 168)
DEFAULT_INTERVAL_HOURS = 24
KEYCHAIN_RETRY_INTERVAL = timedelta(minutes=5)
DEFAULT_RETENTION_COUNT = 7
MIN_RETENTION_COUNT = 1
MAX_RETENTION_COUNT = 30
MAX_BACKUP_BYTES = 16 * 1024 * 1024
MAX_BACKUP_FILES = 19999
MAX_EXPANDED_BACKUP_BYTES = 128 * 1024 * 1024


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        loaded = json.loads(path.read_bytes().decode("utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def get_policy(root: Path) -> dict[str, Any]:
    root = Path(root).expanduser().resolve()
    raw = _read_json_dict(root / AUTO_BACKUP_POLICY_PATH)
    interval = raw.get("interval_hours", DEFAULT_INTERVAL_HOURS)
    if interval not in ALLOWED_INTERVAL_HOURS:
        interval = DEFAULT_INTERVAL_HOURS
    retention = raw.get("retention_count", DEFAULT_RETENTION_COUNT)
    if type(retention) is not int or not (MIN_RETENTION_COUNT <= retention <= MAX_RETENTION_COUNT):
        retention = DEFAULT_RETENTION_COUNT
    vault_id = raw.get("vault_id")
    return {
        "schema_version": 1,
        "enabled": raw.get("enabled") is True,
        "interval_hours": interval,
        "retention_count": retention,
        "vault_id": vault_id if isinstance(vault_id, str) and vault_id else None,
        "updated_at": raw.get("updated_at"),
    }


def update_policy(
    root: Path,
    *,
    enabled: bool,
    interval_hours: int = DEFAULT_INTERVAL_HOURS,
    retention_count: int = DEFAULT_RETENTION_COUNT,
) -> dict[str, Any]:
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    if type(interval_hours) is not int or interval_hours not in ALLOWED_INTERVAL_HOURS:
        raise ValueError(f"interval_hours must be one of {ALLOWED_INTERVAL_HOURS}")
    if type(retention_count) is not int or not (MIN_RETENTION_COUNT <= retention_count <= MAX_RETENTION_COUNT):
        raise ValueError(f"retention_count must be between {MIN_RETENTION_COUNT} and {MAX_RETENTION_COUNT}")

    root = Path(root).expanduser().resolve()
    with guard(root):
        bound_vault_id: str | None = None
        if enabled:
            vstatus = key_store.get_vault_status(root)
            if not vstatus.get("initialized") or not vstatus.get("recovery_verified") or not isinstance(vstatus.get("vault_id"), str):
                raise ValueError(
                    "Vault must be initialized and recovery code verified before enabling scheduled backup"
                )
            bound_vault_id = vstatus["vault_id"]
        policy = {
            "schema_version": 1,
            "enabled": enabled,
            "interval_hours": interval_hours,
            "retention_count": retention_count,
            "vault_id": bound_vault_id,
            "updated_at": _now_iso(),
        }
        _atomic_write_json(root / AUTO_BACKUP_POLICY_PATH, policy)
        return policy


def _record_status(root: Path, status: dict[str, Any]) -> dict[str, Any]:
    payload = {"schema_version": 1, **status}
    _atomic_write_json(root / AUTO_BACKUP_STATUS_PATH, payload)
    return payload


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _next_due_at(policy: dict[str, Any], status: dict[str, Any]) -> datetime | None:
    last_attempt = _parse_iso(status.get("last_run_at"))
    if last_attempt is None:
        return None
    interval = timedelta(hours=policy["interval_hours"])
    if status.get("last_reason") == "skipped_keychain_unavailable":
        interval = KEYCHAIN_RETRY_INTERVAL
    return last_attempt + interval


def _snapshot_contents(manifest: Any) -> dict[str, str] | None:
    hashes = manifest.get("file_hashes") if isinstance(manifest, dict) else None
    if not isinstance(hashes, dict):
        return None
    # The index changes when backups are saved. It is not a workspace content change.
    return {path: digest for path, digest in hashes.items() if path != _BACKUP_INDEX_PATH.as_posix()}


def _validate_expanded_archive(compressed: bytes) -> None:
    """Enforce the same expanded-size and entry-count bounds as manual backup & restore."""
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        expanded = stream.read(MAX_EXPANDED_BACKUP_BYTES + 1)
    if len(expanded) > MAX_EXPANDED_BACKUP_BYTES:
        raise ValueError("expanded_archive_exceeds_128mb_limit")
    with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as tar:
        for count, member in enumerate(tar, 1):
            if count > MAX_BACKUP_FILES + 1:
                raise ValueError("archive_exceeds_20000_entry_limit")
            norm = member.name.replace("\\", "/")
            if norm.startswith("/") or ".." in Path(norm).parts:
                raise ValueError("unsafe_archive_member_path")
            if not (member.isfile() or member.isdir()):
                raise ValueError("unsupported_archive_member_type")


def _has_usable_snapshot(root: Path, record: dict[str, Any], root_key: bytes, vault_id: str) -> bool:
    try:
        package, _used_replica = backup.read_saved_package(
            root, record, max_bytes=MAX_BACKUP_BYTES, format3_only=True,
        )
        archive, header = backup.decrypt_format3(package, root_key)
        _validate_expanded_archive(archive)
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError):
        return False
    return (
        header.get("snapshot_id") == record["backup_id"]
        and header.get("vault_id") == vault_id
        and hashlib.sha256(archive).hexdigest() == record.get("snapshot_hash")
    )


def _prune_scheduled_backups(
    root: Path,
    *,
    retention_count: int,
    root_key: bytes,
    vault_id: str,
) -> tuple[list[str], list[str]]:
    """Prune only oldest scheduled backups beyond retention_count; guarantee >=1 recoverable backup remains."""
    index_file = root / _BACKUP_INDEX_PATH
    vault_dir = root / "state" / "vault" / "backups"
    if not index_file.is_file() or index_file.is_symlink():
        return [], []
    try:
        records = json.loads(index_file.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return [], []
    if not isinstance(records, list) or len(records) <= 1:
        return [], []

    scheduled = [r for r in records if isinstance(r, dict) and r.get("trigger") == "scheduled"]
    if len(scheduled) <= retention_count:
        return [], []

    # Records are appended to the index. Keep the most recent append on a timestamp tie.
    scheduled_sorted = sorted(reversed(scheduled), key=lambda r: str(r.get("created_at") or ""), reverse=True)
    candidate_remove_ids = {
        str(r.get("backup_id"))
        for r in scheduled_sorted[retention_count:]
        if isinstance(r.get("backup_id"), str) and re.fullmatch(r"bk_[0-9a-f]{16}", str(r.get("backup_id")))
    }
    if not candidate_remove_ids:
        return [], []

    # Confirm at least one remaining backup is genuinely recoverable on disk before deleting anything.
    kept_records = [r for r in records if not (isinstance(r, dict) and str(r.get("backup_id")) in candidate_remove_ids)]
    if not kept_records:
        return [], []
    if not any(
        isinstance(record, dict) and _has_usable_snapshot(root, record, root_key, vault_id)
        for record in kept_records
    ):
        return [], ["prune_aborted_no_recoverable_backup_remaining"]

    pruned: list[str] = []
    prune_errors: list[str] = []
    actually_removed_ids: set[str] = set()
    for bid in sorted(candidate_remove_ids):
        file_errors: list[str] = []
        for suffix in (".flowmory3", ".enc", ".meta.json"):
            target = vault_dir / f"{bid}{suffix}"
            if target.is_symlink():
                file_errors.append(f"{bid}{suffix}:symlink_refused")
                continue
            if target.is_file():
                try:
                    target.unlink()
                except OSError as exc:
                    file_errors.append(f"{bid}{suffix}:{exc}")
        if file_errors:
            prune_errors.extend(file_errors)
        else:
            actually_removed_ids.add(bid)
            pruned.append(bid)

    # Retain any entry whose files could not be deleted so the next cycle retries cleanly.
    final_records = [
        r for r in records
        if not (isinstance(r, dict) and str(r.get("backup_id")) in actually_removed_ids)
    ]
    if actually_removed_ids:
        backup._write_backup_index(root, final_records)
    return pruned, prune_errors


def get_status(root: Path) -> dict[str, Any]:
    root = Path(root).expanduser().resolve()
    policy = get_policy(root)
    raw_status = _read_json_dict(root / AUTO_BACKUP_STATUS_PATH)
    records = backup.list_backups(root)
    scheduled_count = sum(1 for r in records if isinstance(r, dict) and r.get("trigger") == "scheduled")
    manual_count = len(records) - scheduled_count

    last_run_at = raw_status.get("last_run_at")
    next_due_at: str | None = None
    if policy["enabled"]:
        due = _next_due_at(policy, raw_status)
        next_due_at = (due or _now_utc()).astimezone().isoformat(timespec="seconds")

    return {
        "policy": policy,
        "last_run_at": last_run_at,
        "last_result": raw_status.get("last_result", "never_run"),
        "last_reason": raw_status.get("last_reason"),
        "last_backup_id": raw_status.get("last_backup_id"),
        "pruned_count": int(raw_status.get("pruned_count") or 0),
        "prune_errors": raw_status.get("prune_errors", []),
        "next_due_at": next_due_at,
        "scheduled_backup_count": scheduled_count,
        "manual_backup_count": manual_count,
        "allowed_intervals": list(ALLOWED_INTERVAL_HOURS),
    }


def run_scheduled_backup(root: Path, *, force: bool = False) -> dict[str, Any]:
    """Run one bounded, fail-closed scheduled encrypted backup under the runtime write lock."""
    root = Path(root).expanduser().resolve()
    with guard(root):
        policy = get_policy(root)
        if not force and not policy["enabled"]:
            return {"status": "disabled", "reason": "auto_backup_disabled"}

        prev = _read_json_dict(root / AUTO_BACKUP_STATUS_PATH)
        if not force:
            due = _next_due_at(policy, prev)
            if due is not None and _now_utc() < due:
                return {"status": "not_due", "reason": "interval_not_elapsed"}

        now_iso = _now_iso()
        vstatus = key_store.get_vault_status(root)
        vault_id = vstatus.get("vault_id")
        if not vstatus.get("initialized") or not vstatus.get("recovery_verified") or not isinstance(vault_id, str):
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "skipped",
                "last_reason": "skipped_vault_unverified",
                "last_backup_id": prev.get("last_backup_id"),
                "pruned_count": 0,
            })
            return {"status": "skipped", "reason": "skipped_vault_unverified"}

        policy_vault_id = policy.get("vault_id")
        if policy_vault_id and policy_vault_id != vault_id:
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "skipped",
                "last_reason": "skipped_vault_mismatch",
                "last_backup_id": prev.get("last_backup_id"),
                "pruned_count": 0,
            })
            return {"status": "skipped", "reason": "skipped_vault_mismatch"}

        try:
            root_key = key_store._load_key_from_storage(root, vault_id)
        except key_store.KeyStorageError:
            root_key = None

        if not root_key:
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "skipped",
                "last_reason": "skipped_keychain_unavailable",
                "last_backup_id": prev.get("last_backup_id"),
                "pruned_count": 0,
            })
            return {"status": "skipped", "reason": "skipped_keychain_unavailable"}

        expected_key_vault_id = f"vlt_{hashlib.sha256(root_key).hexdigest()[:12]}"
        if expected_key_vault_id != vault_id:
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "skipped",
                "last_reason": "skipped_key_vault_mismatch",
                "last_backup_id": prev.get("last_backup_id"),
                "pruned_count": 0,
            })
            return {"status": "skipped", "reason": "skipped_key_vault_mismatch"}

        try:
            bundle = backup.create_backup_bundle(
                root,
                max_files=MAX_BACKUP_FILES,
                max_source_bytes=MAX_EXPANDED_BACKUP_BYTES,
            )
            _validate_expanded_archive(bundle["tar_bytes"])
        except (backup.BackupLimitError, backup.BackupSourceChangedError, OSError, ValueError, tarfile.TarError) as exc:
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "failed",
                "last_reason": str(exc),
                "last_backup_id": prev.get("last_backup_id"),
                "pruned_count": 0,
            })
            return {"status": "failed", "reason": str(exc)}

        existing_records = backup.list_backups(root)
        # The index stores timestamps to the second. Among ties, the last append is newer.
        latest = max(reversed(existing_records), key=lambda record: str(record.get("created_at") or ""), default=None)
        if (
            latest is not None
            and _snapshot_contents(latest.get("manifest")) == _snapshot_contents(bundle["manifest"])
            and _has_usable_snapshot(root, latest, root_key, vault_id)
        ):
            pruned, prune_errors = _prune_scheduled_backups(
                root, retention_count=policy["retention_count"], root_key=root_key, vault_id=vault_id,
            )
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "unchanged_skipped",
                "last_reason": "snapshot_hash_unchanged",
                "last_backup_id": latest["backup_id"],
                "pruned_count": len(pruned),
                "prune_errors": prune_errors,
            })
            return {
                "status": "unchanged_skipped",
                "reason": "snapshot_hash_unchanged",
                "backup_id": latest["backup_id"],
                "pruned_backups": pruned,
                "prune_errors": prune_errors,
            }

        snapshot_id = backup.new_snapshot_id(root, bundle["sha256"])
        tar_bytes = bundle["tar_bytes"]
        pkg_bytes, _header = backup.encrypt_format3(
            tar_bytes,
            root_key,
            vault_id=vault_id,
            snapshot_id=snapshot_id,
        )
        if len(pkg_bytes) > MAX_BACKUP_BYTES:
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "failed",
                "last_reason": "encrypted_package_exceeds_16mb_limit",
                "last_backup_id": prev.get("last_backup_id"),
                "pruned_count": 0,
            })
            return {"status": "failed", "reason": "encrypted_package_exceeds_16mb_limit"}

        record = {
            "backup_id": snapshot_id,
            "wallet": "local:scheduled",
            "trigger": "scheduled",
            "snapshot_hash": bundle["sha256"],
            "byte_size": len(pkg_bytes),
            "created_at": bundle["created_at"],
            "tx_hash": None,
            "manifest": bundle["manifest"],
        }
        try:
            backup.save_snapshot_record(
                root, record, pkg_bytes,
                validate_saved=lambda saved: _has_usable_snapshot(root, saved, root_key, vault_id),
            )
        except (OSError, ValueError) as exc:
            reason = "saved_snapshot_unrecoverable" if str(exc) == "saved_snapshot_unrecoverable" else "backup_write_failed"
            _record_status(root, {
                "last_run_at": now_iso,
                "last_result": "failed",
                "last_reason": reason,
                "last_backup_id": prev.get("last_backup_id"),
                "pruned_count": 0,
            })
            return {"status": "failed", "reason": reason}

        pruned, prune_errors = _prune_scheduled_backups(
            root,
            retention_count=policy["retention_count"],
            root_key=root_key,
            vault_id=vault_id,
        )
        _record_status(root, {
            "last_run_at": now_iso,
            "last_result": "succeeded",
            "last_reason": None,
            "last_backup_id": snapshot_id,
            "pruned_count": len(pruned),
            "prune_errors": prune_errors,
        })
        return {
            "status": "succeeded",
            "backup_id": snapshot_id,
            "byte_size": len(pkg_bytes),
            "snapshot_hash": bundle["sha256"],
            "pruned_backups": pruned,
            "prune_errors": prune_errors,
        }


__all__ = [
    "ALLOWED_INTERVAL_HOURS",
    "AUTO_BACKUP_POLICY_PATH",
    "AUTO_BACKUP_STATUS_PATH",
    "DEFAULT_INTERVAL_HOURS",
    "DEFAULT_RETENTION_COUNT",
    "get_policy",
    "get_status",
    "run_scheduled_backup",
    "update_policy",
]
