"""Core snapshot backup, encryption, and lossless atomic recovery module.

Follows GLOBAL.md and ponytail principles:
- Stdlib first (tarfile, hashlib, json, pathlib, tempfile, shutil) + cryptography (AES-256-GCM, PBKDF2)
- Whitelisted safe directories: wiki/, projects/, state/, raw/
- Excludes sensitive credentials (wallet-auth.json, session secrets, *.tmp)
- No artificial truncation (removes the 1,800-byte prototype limit)
- Verifiable manifest with SHA-256 for every file
- Deterministic key derivation from wallet Ed25519 signature
- Non-destructive, lossless recovery: unpack -> verify -> atomic activate (preserving existing data) -> rebind tools
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import stat
import secrets
import tarfile
import tempfile
import time
from contextlib import contextmanager
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from flowmory import MAX_BACKUP_BYTES as _RESTORABLE_PACKAGE_LIMIT
from flowmory.runtime_lock import runtime_locked
from flowmory.state_io import now_iso as _now_iso

SAFE_DIRS: tuple[str, ...] = ("wiki", "projects", "state", "raw")
EXCLUDE_REL_PATHS: tuple[str, ...] = (
    "state/decision-confirm.key",
    "state/decision-authority.json",
    "state/decisions-v1.json",
    "state/wallet-auth.json",
    "state/webauth.json",
    "state/user-scope.json",
    "state/approved-project-map.json",
    "state/local-withdrawn-ledger.json",
    "state/project-sync-ledger.json",
    "state/federation/version-lock.json",
    "state/auto-backup-policy.json",
    "state/auto-backup-status.json",
    "state/schedule-policy.json",
    "state/vault/backup-index.json",
    "state/workspace-sharing.json",
    ".DS_Store",
)
EXCLUDE_DIR_PREFIXES: tuple[str, ...] = (
    "state/.native-refresh/",
    "state/refresh-metrics/",
    "state/weekly-quality/",
    "state/federation/.staging/",
    "state/federation/cold-archives/",
    "state/collection/",
    "state/tool-binding-plans/",
    "state/project-sync-plans/",
    "state/restore-relocate-plans/",
)
BACKUP_INDEX = Path("state/vault/backup-index.json")
_BACKUP_PACKAGES = BACKUP_INDEX.parent / "backups"
_BACKUP_ID = re.compile(r"bk_[0-9a-f]{16}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BACKUP_INDEX_LIMIT = 32 * 1024 * 1024
# Immutable protocol bytes preserve existing encrypted snapshot compatibility.
# Product naming must not change key derivation or authenticated encryption data.
DERIVATION_SALT: bytes = bytes.fromhex("6c6c6d2d776f726b6d656d2d6261636b75702d7631")
DERIVATION_MESSAGE_TEMPLATE: str = (
    bytes.fromhex("4c4c4d2d576f726b4d656d2064657465726d696e6973746963206261636b7570206b65792064657269766174696f6e2076310a57616c6c65743a207b77616c6c65747d0a507572706f73653a206261636b75702d656e6372797074696f6e").decode("utf-8")
)
MANIFEST_FILENAME: str = "snapshot_manifest.json"
PRODUCT = "flowmory"
EXPORT_FORMAT = PRODUCT + "-format3-v1"
# Local legacy restores have distinct limits from the smaller HTTP transport.
LEGACY_RESTORE_MAX_ENTRIES = 250_000
LEGACY_RESTORE_MAX_BYTES = 8 * 1024 * 1024 * 1024


def get_derivation_message(wallet: str) -> str:
    return DERIVATION_MESSAGE_TEMPLATE.format(wallet=wallet.strip())


def derive_key_from_signature(signature_bytes: bytes, salt: bytes = DERIVATION_SALT) -> bytes:
    """Derive a 256-bit AES-GCM key from an Ed25519 signature using PBKDF2-SHA256."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100000,
    )
    return kdf.derive(signature_bytes)


def encrypt_format3(
    tar_bytes: bytes,
    root_key_R: bytes,
    *,
    vault_id: str,
    snapshot_id: str,
    sequence: int = 1,
    parent_snapshot_id: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Encrypt payload using Format 3 (AES-256-GCM + HKDF wrap of random data key D)."""
    import struct
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes

    D = secrets.token_bytes(32)
    wrap_salt = secrets.token_bytes(16)
    wrap_iv = secrets.token_bytes(12)
    data_iv = secrets.token_bytes(12)

    wrap_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=wrap_salt,
        info=bytes.fromhex("6c776d2d6261636b75702d646174612d6b65792d777261702d7631"),
    ).derive(root_key_R)

    wrapped_data_key = AESGCM(wrap_key).encrypt(wrap_iv, D, bytes.fromhex("6c776d2d646174612d6b65792d777261702d616164"))

    header = {
        "format_version": 3,
        "product": PRODUCT,
        "crypto_suite": "flowmory-aes256-gcm-hkdf-sha256-v1",
        "vault_id": vault_id,
        "key_version": 1,
        "snapshot_id": snapshot_id,
        "sequence": sequence,
        "parent_snapshot_id": parent_snapshot_id,
        "created_at": _now_iso(),
        "wrap_salt": wrap_salt.hex(),
        "wrap_iv": wrap_iv.hex(),
        "wrapped_data_key": wrapped_data_key.hex(),
        "data_iv": data_iv.hex(),
        "payload_bytes": len(tar_bytes),
    }
    header_bytes = json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(D).encrypt(data_iv, tar_bytes, header_bytes)

    package_bytes = b"LWM3" + struct.pack(">Q", len(header_bytes)) + header_bytes + ciphertext
    return package_bytes, header


def decrypt_format3(package_bytes: bytes, root_key_R: bytes) -> tuple[bytes, dict[str, Any]]:
    """Decrypt a Format 3 package bytes using root key R."""
    import struct
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes

    if len(package_bytes) < 12 or not package_bytes.startswith(b"LWM3"):
        raise ValueError("Invalid package format: expected LWM3 magic prefix")

    header_len = struct.unpack(">Q", package_bytes[4:12])[0]
    if len(package_bytes) < 12 + header_len:
        raise ValueError("Truncated package: header length exceeds package bytes")

    header_bytes = package_bytes[12 : 12 + header_len]
    ciphertext = package_bytes[12 + header_len :]

    try:
        header = json.loads(header_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Corrupt package header: {exc}") from exc

    if not isinstance(header, dict) or header.get("product") not in (None, PRODUCT):
        raise ValueError("Snapshot belongs to another product")
    if header.get("crypto_suite") != PRODUCT + "-aes256-gcm-hkdf-sha256-v1":
        raise ValueError("Unsupported snapshot crypto_suite for this product")
    if header.get("format_version") != 3:
        raise ValueError(f"Unsupported format_version: {header.get('format_version')}")

    wrap_salt = bytes.fromhex(header["wrap_salt"])
    wrap_iv = bytes.fromhex(header["wrap_iv"])
    wrapped_data_key = bytes.fromhex(header["wrapped_data_key"])
    data_iv = bytes.fromhex(header["data_iv"])

    wrap_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=wrap_salt,
        info=bytes.fromhex("6c776d2d6261636b75702d646174612d6b65792d777261702d7631"),
    ).derive(root_key_R)

    try:
        D = AESGCM(wrap_key).decrypt(wrap_iv, wrapped_data_key, bytes.fromhex("6c776d2d646174612d6b65792d777261702d616164"))
    except Exception as exc:
        raise ValueError(f"Key unwrap failed (incorrect root key R): {exc}") from exc

    try:
        tar_bytes = AESGCM(D).decrypt(data_iv, ciphertext, header_bytes)
    except Exception as exc:
        raise ValueError(f"Payload decryption failed (corrupted ciphertext or modified AAD): {exc}") from exc

    return tar_bytes, header


def encrypt_bytes(plain_bytes: bytes, key: bytes) -> bytes:
    """Encrypt plain bytes with AES-256-GCM. Returns packed 12-byte IV + ciphertext (with 16-byte tag)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    iv = secrets.token_bytes(12)
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(iv, plain_bytes, None)
    return iv + ciphertext


def decrypt_bytes(encrypted_bytes: bytes, key: bytes) -> bytes:
    """Decrypt packed IV + ciphertext using AES-256-GCM."""
    if len(encrypted_bytes) < 28:
        raise ValueError("Encrypted data is too short to be valid (minimum 28 bytes required)")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    iv = encrypted_bytes[:12]
    ciphertext = encrypted_bytes[12:]
    aesgcm = AESGCM(key)
    try:
        return aesgcm.decrypt(iv, ciphertext, None)
    except Exception as exc:
        raise ValueError(f"Decryption failed (invalid key or corrupted ciphertext): {exc}") from exc


def _is_safe_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if norm in EXCLUDE_REL_PATHS or any(
        norm.startswith(prefix) or norm == prefix.rstrip("/") for prefix in EXCLUDE_DIR_PREFIXES
    ):
        return False
    if norm.endswith(".tmp") or ".tmp." in norm:
        return False
    if any(part.startswith(".") and part != "." for part in Path(norm).parts):
        return False
    if "vault" in Path(norm).parts and "backups" in Path(norm).parts:
        # Don't recursively backup old backup bundles
        return False
    return True


class BackupLimitError(ValueError):
    """The source cannot fit the caller's snapshot limits."""


class BackupSourceChangedError(ValueError):
    """The included file set or contents changed while taking the snapshot."""


class BackupWithdrawalError(ValueError):
    """The current export authorization cannot be verified."""


_PORTABLE_COLLECTION = "state/collection-portable.json"
_OPAQUE_WIKI = (
    "wiki/entities/", "wiki/global/", "wiki/insights/", "wiki/projects/",
    "wiki/read/", "wiki/review/", "wiki/summaries/", "wiki/unified/",
)
_OPAQUE_WIKI_PAGES = {"wiki/index.md", "wiki/log.md", "wiki/overview.md"}
_PORTABLE_METADATA = {_PORTABLE_COLLECTION, "state/project-map.json", "state/context-policy.json"}


def _opaque_legacy_capture(rel: str) -> bool:
    return rel.startswith("raw/tool-snapshots/") or rel == "state/behavior/current.json"


def _withdrawal_boundaries(root: Path) -> tuple[dict[str, str], set[str], set[str]]:
    from flowmory.memory_federation import _load_withdrawn_state
    from flowmory.project_id import WORKSPACE_SHARING_PATH, ambiguous_workspace_ids

    excluded, forgotten, paused, _ = _load_withdrawn_state(root)
    if os.path.lexists(root / "state/approved-project-map.json") or os.path.lexists(root / WORKSPACE_SHARING_PATH):
        paused |= ambiguous_workspace_ids(root)
    return excluded, forgotten, paused


def _path_withdrawn(root: Path, value: Any, excluded: dict[str, str]) -> bool:
    """Match identical paths and directory descendants across runtime moves."""
    if not isinstance(value, str) or not value:
        return False

    def identities(path: str) -> set[str]:
        normalized = path.replace("\\", "/").rstrip("/")
        result = {normalized}
        if match := re.search(r"(raw/(?:tool-snapshots|events)(?:/.*)?)$", normalized):
            result.add(match[1])
        candidate = Path(normalized)
        if candidate.is_absolute() and candidate.is_relative_to(root):
            result.add(candidate.relative_to(root).as_posix())
        return result

    paths = identities(value)
    return any(path == base or path.startswith(base + "/") for record in excluded
               for base in identities(record) for path in paths)


def _event_withdrawn(root: Path, path: Path, event: dict[str, Any], excluded, forgotten, paused) -> bool:
    event_id, project_id = event.get("event_id"), event.get("project_id")
    project_path, files = event.get("project_path"), event.get("files_touched", [])
    if (not isinstance(event_id, str) or not event_id or not isinstance(project_id, str)
            or not project_id or not isinstance(project_path, str) or not Path(project_path).is_absolute()
            or not isinstance(files, list) or any(not isinstance(item, str) for item in files)):
        return True
    return (event_id in forgotten or path.stem in forgotten or project_id in paused
            or _path_withdrawn(root, project_path, excluded)
            or any(_path_withdrawn(root, item, excluded)
                   or _path_withdrawn(root, str(Path(project_path) / item), excluded) for item in files))


def _snapshot_withdrawals(root: Path) -> tuple[dict[str, str], set[str], set[str]]:
    try:
        return _withdrawal_boundaries(root)
    except (OSError, ValueError) as exc:
        raise BackupWithdrawalError("Backup authorization could not be verified") from exc


def _has_publication_artifacts(root: Path) -> bool:
    from flowmory import collection, memory_federation as federation

    return any(os.path.lexists(root / path) for path in (
        federation.RELEASE_PATH, federation.RELEASES_DIR, collection.DIRECTORY,
    ))


def _snapshot_publication_paths(root: Path) -> tuple[set[str] | None, bool]:
    """Select current, authorized artifacts; obsolete publication bodies stay local."""
    from flowmory import collection, memory_federation as federation, publication

    pointer_path = root / federation.RELEASE_PATH
    if not _has_publication_artifacts(root):
        return None, False
    try:
        configured = collection._config(root)
        current = collection.load(root)
        digest = collection._inputs_digest(root, configured)
        collection_stale = bool(current.get('release_id') and (
            current.get('config_sha256') != digest or collection._health(root)['status'] in {'blocked', 'error'}
        ))
        if collection_stale:
            return set(), True
        if not os.path.lexists(pointer_path):
            return set(), True
        payload = federation._load_release(root, require_digest=True)
        release = payload.get("release_id")
        if not release or payload.get("status") == "paused":
            return set(), True
        pointer = json.loads(_read_snapshot_file(pointer_path, max_bytes=64 * 1024))
        release_path = federation.RELEASES_DIR / f"{release}.json"
        stored_bytes = _read_snapshot_file(root / release_path)
        if hashlib.sha256(stored_bytes).hexdigest() != pointer.get("sha256"):
            return set(), True
        stored = json.loads(stored_bytes)
        # A filtered/reassigned release does not authorize exporting its old bytes.
        if (any(stored.get(field) != payload.get(field) for field in (
                    "claims", "central_contract", "canonical_source_selection",
                ))
                or stored.get("collection_release_id") and (
                    current.get("release_id") != stored["collection_release_id"]
                    or current.get("config_sha256") != digest
                )):
            return set(), True
        allowed = {federation.RELEASE_PATH.as_posix(), release_path.as_posix(),
                   (federation.RELEASES_DIR / f"{release}-workflow.md").as_posix(),
                   (federation.RELEASES_DIR / f"{release}-conflicts.md").as_posix(),
                   (federation.RELEASES_DIR / release / publication.RELEASE_PROOF_NAME).as_posix(),
                   *payload.get("view_hashes", {}), *payload.get("release_files", {})}
        if projection := pointer.get("read_projection"):
            allowed.add(projection["path"])
        return allowed, False
    except (OSError, ValueError, TypeError, KeyError):
        return set(), True


def _snapshot_paths(root: Path) -> dict[str, Path]:
    """Enumerate included regular files, surfacing traversal errors."""
    from flowmory import project_id

    files: dict[str, Path] = {}
    excluded, forgotten, paused = _snapshot_withdrawals(root)
    restrict = bool(excluded or forgotten or paused)
    derived, stale = _snapshot_publication_paths(root) if not restrict else (None, False)
    revoked = project_id.revoked_workspace_bindings(root)
    scoped_events = os.path.lexists(root / project_id.WORKSPACE_SHARING_PATH)
    approved = project_id.active_workspace_bindings(root) if scoped_events else {}

    def authorized(rel: str, path: Path) -> bool:
        if restrict and (_path_withdrawn(root, rel, excluded) or _path_withdrawn(root, str(path), excluded)):
            return False
        if (restrict or scoped_events) and rel.startswith("raw/events/") and path.suffix == ".json":
            if path.stem in forgotten:
                return False
            try:
                event = json.loads(_read_snapshot_file(path, max_bytes=256 * 1024))
            except (OSError, ValueError):
                # Unattributed event bytes must stay local while an export is restricted.
                return not (restrict or revoked)
            if not isinstance(event, dict):
                return not (restrict or revoked)
            if (restrict or revoked) and _event_withdrawn(root, path, event, excluded, forgotten, paused):
                return False
            return not project_id.workspace_path_is_revoked(
                event.get("project_path"), revoked, approved, evidence_project=event.get("project_id"),
            )
        if not restrict:
            if (stale or revoked) and _opaque_legacy_capture(rel):
                return False
            if derived is not None and (rel.startswith("state/federation/") or rel in _OPAQUE_WIKI_PAGES
                                        or rel.startswith(_OPAQUE_WIKI)):
                return rel in derived
            return True
        if rel.split("/", 1)[0] in {"raw", "projects", "state"}:
            return rel in _PORTABLE_METADATA
        # These are materialized views and old archives whose contents cannot
        # independently prove current authorization. Safe collection rows are
        # exported separately, and attributable events can regenerate views.
        return rel not in _OPAQUE_WIKI_PAGES and not rel.startswith(_OPAQUE_WIKI)

    def fail(error):
        raise error

    for folder_name in SAFE_DIRS:
        target = root / folder_name
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(mode):
            for directory, dirs, names in os.walk(target, onerror=fail, followlinks=False):
                parent = Path(directory)
                dirs[:] = sorted(name for name in dirs if _is_safe_file((parent / name).relative_to(root).as_posix()))
                for name in sorted(names):
                    path = parent / name
                    rel = path.relative_to(root).as_posix()
                    if _is_safe_file(rel) and stat.S_ISREG(path.lstat().st_mode) and authorized(rel, path):
                        files[rel] = path
        elif (stat.S_ISREG(mode) and not target.is_symlink() and _is_safe_file(folder_name)
              and authorized(folder_name, target)):
            files[folder_name] = target
    from flowmory.project_export import PORTABLE
    from flowmory.decision_store import LEDGER
    files.pop(PORTABLE, None)
    if os.path.lexists(root / LEDGER):
        files[PORTABLE] = root / LEDGER
    return files


@contextmanager
def _snapshot_stream(path: Path):
    """Bind a regular source inode without following any path-component link.

    Adapted from LLM-WorkMem 4b4920617092c275b191ad195bce32c8d8cc8e73.
    MIT License; Copyright (c) 2026 Xuan Guo; see LICENSE.
    """
    path = path.absolute()
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=directory,
            )
            os.close(directory)
            directory = child
        # A raced-in FIFO must not block before the regular-file check.
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as stream:
        initial = os.fstat(stream.fileno())
        if not stat.S_ISREG(initial.st_mode):
            raise ValueError("Backup source is not a regular file")
        yield stream, initial
        final = os.fstat(stream.fileno())
        try:
            observed = path.stat(follow_symlinks=False)
        except FileNotFoundError as exc:
            raise BackupSourceChangedError(
                "Backup source changed during snapshot; retry backup"
            ) from exc
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if any(getattr(initial, name) != getattr(final, name)
               or getattr(initial, name) != getattr(observed, name) for name in fields):
            raise BackupSourceChangedError(
                "Backup source changed during snapshot; retry backup"
            )


def _read_snapshot_file(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read one safely bound file while preserving transport limit errors."""
    with _snapshot_stream(path) as (stream, initial):
        if max_bytes is not None and initial.st_size > max_bytes:
            raise BackupLimitError("Snapshot exceeds the source size limit")
        content = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        if max_bytes is not None and len(content) > max_bytes:
            raise BackupLimitError("Snapshot exceeds the source size limit")
        return content


def _check_snapshot_limits(paths, *, max_files=None, max_source_bytes=None):
    if max_files is not None and len(paths) > max_files:
        raise BackupLimitError("Snapshot exceeds the file count limit")
    if max_source_bytes is not None:
        total = 0
        for path in paths.values():
            total += path.lstat().st_size
            if total > max_source_bytes:
                raise BackupLimitError("Snapshot exceeds the source size limit")


def _snapshot_member(root: Path, rel: str, path: Path, max_bytes: int | None) -> bytes:
    from flowmory.project_export import PORTABLE, backup_bytes
    if rel == PORTABLE:
        content = backup_bytes(root)
        if max_bytes is not None and len(content) > max_bytes:
            raise BackupLimitError("Decision history exceeds snapshot limit")
        return content
    if rel == _PORTABLE_COLLECTION:
        from flowmory.collection import portable_export

        try:
            content = portable_export(root)
        except (KeyError, TypeError, ValueError) as exc:
            raise BackupWithdrawalError("Portable collection authorization could not be verified") from exc
        if max_bytes is not None and len(content) > max_bytes:
            raise BackupLimitError("Snapshot exceeds the source size limit")
        return content
    return (_read_snapshot_file(path) if max_bytes is None else
            _read_snapshot_file(path, max_bytes=max_bytes))


@runtime_locked
def create_backup_manifest(root: Path, *, max_source_bytes: int | None = None) -> dict[str, Any]:
    """Hash one source file at a time without retaining the full dataset."""
    from flowmory.project_id import revoked_workspace_bindings

    root = root.resolve()
    files = _snapshot_paths(root)
    _check_snapshot_limits(files, max_source_bytes=max_source_bytes)
    file_hashes = {}
    total_bytes = 0
    for rel, path in files.items():
        content = _snapshot_member(root, rel, path, None if max_source_bytes is None else max_source_bytes - total_bytes)
        total_bytes += len(content)
        file_hashes[rel] = hashlib.sha256(content).hexdigest()
    return {
        "manifest_version": 2,
        "product": PRODUCT,
        "created_at": _now_iso(),
        "total_files": len(files),
        "total_bytes": total_bytes,
        "file_hashes": file_hashes,
        "project_ids": sorted({Path(rel).parent.name for rel in files if Path(rel).parts[0] == "projects"}),
        "safe_dirs": list(SAFE_DIRS),
        "withdrawal_filtered": any(_snapshot_withdrawals(root)) or bool(revoked_workspace_bindings(root)) or (
            _has_publication_artifacts(root) and "state/federation/release.json" not in files
        ),
    }


@runtime_locked
def create_backup_bundle(root: Path, *, max_files: int | None = None,
                         max_source_bytes: int | None = None) -> dict[str, Any]:
    """Preflight, then verify the file set and hashes while packing each file.

    The existing runtime lock coordinates project writers. External filesystem
    changes fail the manifest checks; no unreadable candidate is silently skipped.
    """
    root = root.resolve()
    initial_withdrawals = _snapshot_withdrawals(root)
    candidates = _snapshot_paths(root)
    _check_snapshot_limits(candidates, max_files=max_files,
                           max_source_bytes=max_source_bytes)
    manifest = (create_backup_manifest(root) if max_source_bytes is None else
                create_backup_manifest(root, max_source_bytes=max_source_bytes))
    paths = _snapshot_paths(root)
    _check_snapshot_limits(paths, max_files=max_files, max_source_bytes=max_source_bytes)
    if paths.keys() != candidates.keys() or paths.keys() != manifest["file_hashes"].keys():
        raise BackupSourceChangedError("Backup source changed during snapshot; retry backup")
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    bio = io.BytesIO()
    total_bytes = 0
    with tarfile.open(fileobj=bio, mode="w:gz", compresslevel=9) as tar:
        ti = tarfile.TarInfo(name=MANIFEST_FILENAME)
        ti.size = len(manifest_bytes)
        ti.mtime = int(time.time())
        ti.mode = 0o644
        tar.addfile(ti, io.BytesIO(manifest_bytes))
        for rel_path, path in sorted(paths.items()):
            content = _snapshot_member(root, rel_path, path, None if max_source_bytes is None else max_source_bytes - total_bytes)
            total_bytes += len(content)
            if hashlib.sha256(content).hexdigest() != manifest["file_hashes"][rel_path]:
                raise BackupSourceChangedError("Backup source changed during snapshot; retry backup")
            ti = tarfile.TarInfo(name=rel_path)
            ti.size = len(content)
            ti.mtime = int(time.time())
            ti.mode = 0o644
            tar.addfile(ti, io.BytesIO(content))
    if _snapshot_paths(root).keys() != paths.keys():
        raise BackupSourceChangedError("Backup source changed during snapshot; retry backup")
    # Detect changes made after an earlier file was already packed. Runtime
    # writers hold the same lock; this also rejects observed external changes.
    total_bytes = 0
    for rel_path, path in paths.items():
        content = _snapshot_member(root, rel_path, path, None if max_source_bytes is None else max_source_bytes - total_bytes)
        total_bytes += len(content)
        if hashlib.sha256(content).hexdigest() != manifest["file_hashes"][rel_path]:
            raise BackupSourceChangedError("Backup source changed during snapshot; retry backup")
    if _snapshot_paths(root).keys() != paths.keys() or _snapshot_withdrawals(root) != initial_withdrawals:
        raise BackupSourceChangedError("Backup source changed during snapshot; retry backup")
    tar_bytes = bio.getvalue()
    bundle_hash = hashlib.sha256(tar_bytes).hexdigest()
    manifest["bundle_sha256"] = bundle_hash
    return {
        "version": 2, "sha256": bundle_hash, "byte_size": len(tar_bytes),
        "tar_bytes": tar_bytes, "tar_base64": base64.b64encode(tar_bytes).decode("ascii"),
        "manifest": manifest, "file_count": manifest["total_files"],
        "created_at": manifest["created_at"],
    }


@runtime_locked
def save_encrypted_backup(
    root: Path,
    *,
    wallet: str,
    tar_bytes: bytes,
    key: bytes,
    manifest: dict[str, Any],
    tx_hash: str | None = None,
) -> dict[str, Any]:
    """Save a local export. The legacy tx_hash argument supplies no attestation."""
    root = root.resolve()
    bundle_hash = hashlib.sha256(tar_bytes).hexdigest()
    backup_id = new_snapshot_id(root, bundle_hash)
    encrypted_bytes = encrypt_bytes(tar_bytes, key)

    record = {
        "backup_id": backup_id,
        "wallet": wallet,
        "snapshot_hash": bundle_hash,
        "encrypted_sha256": hashlib.sha256(encrypted_bytes).hexdigest(),
        "byte_size": len(encrypted_bytes),
        "raw_byte_size": len(tar_bytes),
        "created_at": manifest.get("created_at") or _now_iso(),
        "tx_hash": None,
        "manifest": manifest,
    }
    return _save_package(root, record, encrypted_bytes, format3=False)


def _snapshot_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"bk_[0-9a-f]{16}", value):
        raise ValueError("Invalid backup_id")
    return value


def _verify_staged_snapshot(staged_dir: Path) -> dict[str, Any]:
    manifest_file = staged_dir / MANIFEST_FILENAME
    if not manifest_file.is_file() or manifest_file.is_symlink():
        raise ValueError("Snapshot manifest is missing or unsafe")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("product") not in (None, PRODUCT):
        raise ValueError("Snapshot manifest belongs to another product")
    file_hashes = manifest.get("file_hashes")
    if not isinstance(file_hashes, dict):
        raise ValueError("Snapshot file hashes are missing")
    for rel_p, exp_hash in file_hashes.items():
        path = Path(rel_p)
        if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in SAFE_DIRS:
            raise ValueError("Unsafe snapshot manifest path")
        f = staged_dir / path
        if f.is_symlink() or not f.is_file() or hashlib.sha256(f.read_bytes()).hexdigest() != exp_hash:
            raise ValueError(f"Hash verification failed for {rel_p}")
    for f in staged_dir.rglob("*"):
        if f.is_symlink():
            raise ValueError("Snapshot links are not supported")
        rel_p = f.relative_to(staged_dir).as_posix()
        if f.is_file() and rel_p != MANIFEST_FILENAME and rel_p not in file_hashes:
            raise ValueError(f"Untrusted unmanifested file found in backup: {rel_p}")
    return manifest


def new_snapshot_id(root: Path, archive_sha256: str) -> str:
    """Allocate within the caller's writer lock without replacing an older package."""
    backup_id = f"bk_{archive_sha256[:16]}"
    existing = {row["backup_id"] for row in list_backups(root)}
    while backup_id in existing or any(os.path.lexists(root / _BACKUP_PACKAGES / f"{backup_id}{suffix}")
                                       for suffix in (".meta.json", ".flowmory3", ".enc")):
        backup_id = f"bk_{secrets.token_hex(8)}"
    return backup_id


def _valid_backup_record(record: Any, backup_id: str | None = None) -> bool:
    if not isinstance(record, dict):
        return False
    identifier = record.get("backup_id")
    valid = (
        isinstance(identifier, str) and _BACKUP_ID.fullmatch(identifier) is not None
        and (backup_id is None or identifier == backup_id)
        and isinstance(record.get("wallet"), str) and bool(record["wallet"])
        and isinstance(record.get("created_at"), str) and bool(record["created_at"])
        and isinstance(record.get("snapshot_hash"), str) and _SHA256.fullmatch(record["snapshot_hash"]) is not None
        and type(record.get("byte_size")) is int and record["byte_size"] >= 28
        and (record.get("encrypted_sha256") is None or (
            isinstance(record["encrypted_sha256"], str) and _SHA256.fullmatch(record["encrypted_sha256"]) is not None
        ))
    )
    if not valid:
        return False
    try:
        datetime.fromisoformat(record["created_at"])
    except ValueError:
        return False
    return True


def _historical_attestation(record: Any) -> bool:
    """Preserve the old display-only index record without trusting it to index a package."""
    return (isinstance(record, dict) and set(record) == {"backup_id", "wallet", "tx_hash"}
            and all(isinstance(value, str) and value for value in record.values())
            and _BACKUP_ID.fullmatch(record["backup_id"]) is not None)


class _BackupNeedsKey(ValueError):
    def __init__(self, record: dict[str, Any]):
        super().__init__("Legacy backup requires verification with its original key")
        self.record = record


def _read_package_copy(path: Path, record: dict[str, Any], *, max_bytes: int, format3_only: bool) -> bytes:
    package = _read_snapshot_file(path, max_bytes=max_bytes)
    if len(package) != record["byte_size"] or len(package) < 28:
        raise ValueError("Backup length does not match metadata")
    format3 = package.startswith(b"LWM3")
    if format3_only and not format3:
        raise ValueError("Snapshot is not a Format 3 package")
    if format3:
        header_end = 12 + int.from_bytes(package[4:12], "big")
        if not 12 < header_end <= min(8192, len(package) - 16):
            raise ValueError("Invalid backup header bounds")
        header = json.loads(package[12:header_end])
        if (not isinstance(header, dict) or header.get("snapshot_id") != record["backup_id"]
                or header.get("format_version") != 3 or header.get("product") not in (None, PRODUCT)
                or header.get("crypto_suite") != "flowmory-aes256-gcm-hkdf-sha256-v1"
                or header.get("payload_bytes") != len(package) - header_end - 16):
            raise ValueError("Backup header does not match metadata")
    if record.get("encrypted_sha256") is not None and hashlib.sha256(package).hexdigest() != record["encrypted_sha256"]:
        raise ValueError("Backup ciphertext does not match metadata")
    return package


def read_saved_package(root: Path, record: dict[str, Any], *, max_bytes: int = _RESTORABLE_PACKAGE_LIMIT,
                       format3_only: bool = False, allow_unverified_legacy: bool = False) -> tuple[bytes, bool]:
    """Return the matching package and whether a Format 3 replica replaced its primary."""
    if not _valid_backup_record(record):
        raise ValueError("Invalid backup metadata")
    base = root.resolve() / _BACKUP_PACKAGES
    backup_id = record["backup_id"]
    primary = base / f"{backup_id}.flowmory3"
    replica = base / f"{backup_id}.enc"
    try:
        if primary.is_symlink():
            raise ValueError("Snapshot file is unsafe")
        package = _read_package_copy(primary, record, max_bytes=max_bytes, format3_only=True)
    except (OSError, ValueError) as exc:
        primary_missing = isinstance(exc, FileNotFoundError)
        if not (primary_missing or record.get("encrypted_sha256")):
            raise
        try:
            package = _read_package_copy(
                replica, record, max_bytes=max_bytes, format3_only=format3_only or not primary_missing,
            )
        except OSError as replica_error:
            raise ValueError("No safe backup copy is available") from replica_error
        used_replica = package.startswith(b"LWM3")
    else:
        used_replica = False
        if not record.get("encrypted_sha256"):
            # Historical Format 3 records could be indexed without a digest only
            # when their two original copies agree.
            try:
                matching_copy = _read_snapshot_file(replica, max_bytes=max_bytes)
            except FileNotFoundError:
                pass
            else:
                if matching_copy != package:
                    raise ValueError("Cannot verify a legacy backup without matching replicas")
                return package, used_replica
    if not record.get("encrypted_sha256") and not allow_unverified_legacy:
        raise _BackupNeedsKey(record)
    return package, used_replica


def _verified_backup_sidecar(root: Path, sidecar: Path) -> tuple[dict[str, Any], bool]:
    backup_id = sidecar.name.removesuffix(".meta.json")
    if not _BACKUP_ID.fullmatch(backup_id):
        raise ValueError("Invalid backup metadata filename")
    record = json.loads(_read_snapshot_file(sidecar, max_bytes=_BACKUP_INDEX_LIMIT))
    if not _valid_backup_record(record, backup_id):
        raise ValueError("Invalid backup metadata")
    _package, used_replica = read_saved_package(root, record)
    return record, used_replica


def backup_catalog(root: Path, wallet: str | None = None, *, verify_indexed_packages: bool = True) -> dict[str, Any]:
    """Recover index entries, optionally recheck their packages, and report replica use."""
    root = root.resolve()
    index_status = "healthy"
    try:
        records = json.loads(_read_snapshot_file(root / BACKUP_INDEX, max_bytes=_BACKUP_INDEX_LIMIT))
        if not isinstance(records, list) or any(
            not (_valid_backup_record(row) or _historical_attestation(row)) for row in records
        ) or len({row["backup_id"] for row in records}) != len(records):
            raise ValueError("Invalid backup index")
    except FileNotFoundError:
        records = []
        index_status = "missing"
    except (OSError, ValueError):
        records = []
        index_status = "reconstructed"

    known = {row["backup_id"]: row for row in records}
    skipped = 0
    needs_key = []
    replica_backups = []
    directory = root / _BACKUP_PACKAGES
    try:
        if directory.resolve() != directory:
            raise ValueError("Unsafe backup directory")
        sidecars = {path.name.removesuffix(".meta.json"): path for path in sorted(directory.iterdir())
                    if path.name.endswith(".meta.json")}
    except FileNotFoundError:
        sidecars = {}
    except (OSError, RuntimeError, ValueError):
        return {"backups": [], "index": {"status": "unavailable"}}
    for backup_id in dict.fromkeys([*known, *sidecars]):
        indexed = known.get(backup_id)
        if indexed and indexed.get("encrypted_sha256"):
            if not verify_indexed_packages or wallet and indexed["wallet"] != wallet:
                continue
            try:
                _package, used_replica = read_saved_package(root, indexed)
            except (OSError, ValueError, TypeError):
                skipped += 1
                known.pop(backup_id)
            else:
                if used_replica:
                    replica_backups.append(backup_id)
            continue
        if backup_id not in sidecars:
            continue
        try:
            verified, used_replica = _verified_backup_sidecar(root, sidecars[backup_id])
        except _BackupNeedsKey as exc:
            if not wallet or exc.record["wallet"] == wallet:
                needs_key.append({key: exc.record[key] for key in ("backup_id", "created_at", "byte_size")})
            if known.pop(backup_id, None) is not None:
                index_status = "reconstructed"
        except (OSError, ValueError, TypeError):
            skipped += 1
            if known.pop(backup_id, None) is not None:
                index_status = "reconstructed"
        else:
            if used_replica and (not wallet or verified["wallet"] == wallet):
                replica_backups.append(backup_id)
            if verified != indexed:
                known[backup_id] = verified
                index_status = "reconstructed"

    records = sorted((row for row in known.values() if not wallet or row.get("wallet") == wallet),
                     key=lambda row: str(row.get("created_at") or ""), reverse=True)
    index = {"status": index_status, "skipped_packages": skipped}
    if needs_key:
        index["needs_key"] = sorted(needs_key, key=lambda row: row["created_at"], reverse=True)
    if replica_backups:
        index["replica_backups"] = replica_backups
    return {"backups": records, "index": index}


def legacy_backup_candidate(root: Path, backup_id: str, wallet: str | None = None) -> dict[str, Any] | None:
    """Find one attributable unverified package for the authenticated restore path."""
    if not _BACKUP_ID.fullmatch(backup_id):
        return None
    try:
        _verified_backup_sidecar(root, root.resolve() / _BACKUP_PACKAGES / f"{backup_id}.meta.json")
    except _BackupNeedsKey as exc:
        if not wallet or exc.record["wallet"] == wallet:
            return exc.record
    except (OSError, ValueError, TypeError):
        pass
    return None


@runtime_locked
def confirm_legacy_ciphertext(root: Path, record: dict[str, Any], package: bytes, archive: bytes) -> None:
    """Promote a candidate only after its key authenticated the staged archive."""
    from flowmory.publication import _write_bytes

    backup_id = record["backup_id"]
    if (legacy_backup_candidate(root, backup_id, record["wallet"]) != record
            or hashlib.sha256(archive).hexdigest() != record["snapshot_hash"]):
        raise ValueError("Legacy backup identity or decrypted checksum does not match its metadata")
    current, _used_replica = read_saved_package(root, record, allow_unverified_legacy=True)
    if current != package:
        raise ValueError("Legacy backup changed during restore preparation")
    verified = {**record, "encrypted_sha256": hashlib.sha256(package).hexdigest()}
    _write_bytes(root, _BACKUP_PACKAGES / f"{backup_id}.meta.json",
                 json.dumps(verified, ensure_ascii=False, indent=2).encode("utf-8"))
    _write_backup_index(root, list_backups(root))


def list_backups(root: Path, wallet: str | None = None) -> list[dict[str, Any]]:
    """Return indexed metadata; callers that open a package validate that package separately."""
    return backup_catalog(root, wallet, verify_indexed_packages=False)["backups"]


def _write_backup_index(root: Path, records: list[dict[str, Any]]) -> None:
    from flowmory.publication import _write_bytes

    raw = json.dumps(records, ensure_ascii=False, indent=2).encode("utf-8")
    if len(raw) > _BACKUP_INDEX_LIMIT:
        raise BackupLimitError("Backup index exceeds the supported size")
    _write_bytes(root, BACKUP_INDEX, raw)


@runtime_locked
def repair_backup_index(root: Path, wallet: str | None = None) -> dict[str, Any]:
    """Persist the verified catalog on explicit request under the writer lock."""
    catalog = backup_catalog(root)
    if catalog["index"]["status"] == "reconstructed":
        _write_backup_index(root, catalog["backups"])
        catalog["index"]["status"] = "repaired"
    if wallet:
        scoped = backup_catalog(root, wallet)
        scoped["index"]["status"] = catalog["index"]["status"]
        return scoped
    return catalog


def _save_package(root: Path, record: dict[str, Any], package: bytes, *, format3: bool,
                  validate_saved: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    from flowmory.publication import _write_bytes

    backup_id = record["backup_id"]
    if not _valid_backup_record(record) or record["byte_size"] != len(package):
        raise ValueError("Invalid backup record")
    catalog = backup_catalog(root, verify_indexed_packages=False)
    if catalog["index"]["status"] == "unavailable":
        raise ValueError("Backup package directory is unsafe")
    if any(row["backup_id"] == backup_id for row in catalog["backups"]):
        raise ValueError("Backup identifier already exists")
    record = {**record, "encrypted_sha256": hashlib.sha256(package).hexdigest()}
    if format3:
        _write_bytes(root, _BACKUP_PACKAGES / f"{backup_id}.flowmory3", package, immutable=True)
    _write_bytes(root, _BACKUP_PACKAGES / f"{backup_id}.enc", package, immutable=True)
    if validate_saved is not None and not validate_saved(record):
        raise ValueError("saved_snapshot_unrecoverable")
    _write_bytes(root, _BACKUP_PACKAGES / f"{backup_id}.meta.json",
                 json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8"), immutable=True)
    _write_backup_index(root, [*catalog["backups"], record])
    return record


@runtime_locked
def save_snapshot_record(root: Path, record: dict[str, Any], package: bytes, *,
                         validate_saved: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    return _save_package(root.resolve(), record, package, format3=True, validate_saved=validate_saved)


@runtime_locked
def restore_backup(
    root: Path,
    *,
    backup_id: str | None = None,
    encrypted_bytes: bytes | None = None,
    key: bytes | None = None,
    signature: str | bytes | None = None,
    target_dir: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Restore a legacy encrypted snapshot using the current staged transaction.

    A restore never writes tool configuration from an archived machine. Callers
    must preview and confirm a new project binding separately. ``home`` remains
    accepted for older callers but does not authorize a binding.
    """
    from flowmory.harvest import canonical_data_root
    from flowmory.restore_activation import activate, guard

    root = canonical_data_root(root)
    destination = canonical_data_root(target_dir or root)
    if key is None:
        if signature is None:
            raise ValueError("Either encryption key or wallet signature must be provided")
        sig_bytes = bytes.fromhex(signature) if isinstance(signature, str) else signature
        key = derive_key_from_signature(sig_bytes)
    if backup_id is not None:
        backup_id = _snapshot_id(backup_id)
    if encrypted_bytes is None:
        if not backup_id:
            raise ValueError("Must provide either backup_id or encrypted_bytes")
        vault_file = root / "state" / "vault" / "backups" / f"{backup_id}.enc"
        if not vault_file.is_file() or vault_file.is_symlink():
            vault_file = destination / "state" / "vault" / "backups" / f"{backup_id}.enc"
        if not vault_file.is_file() or vault_file.is_symlink():
            raise ValueError(f"Backup file for {backup_id} was not found in vault")
        encrypted_bytes = vault_file.read_bytes()

    plain_tar_bytes = decrypt_bytes(encrypted_bytes, key)
    bundle_hash = hashlib.sha256(plain_tar_bytes).hexdigest()
    with tempfile.TemporaryDirectory() as temporary:
        staged = Path(temporary)
        with tarfile.open(fileobj=io.BytesIO(plain_tar_bytes), mode="r:*") as tar:
            members = []
            total_bytes = 0
            for member in tar:
                members.append(member)
                if len(members) > LEGACY_RESTORE_MAX_ENTRIES:
                    raise ValueError("Snapshot exceeds the archive entry limit")
                if member.isfile():
                    total_bytes += member.size
                if total_bytes > LEGACY_RESTORE_MAX_BYTES:
                    raise ValueError("Snapshot exceeds the local restore size limit")
                norm = member.name.replace("\\", "/")
                if norm.startswith("/") or ".." in Path(norm).parts:
                    raise PermissionError(f"Zip-Slip path traversal rejected: {member.name}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError("Snapshot links and special files are not supported")
            if hasattr(tarfile, "data_filter"):
                tar.extractall(path=staged, members=members, filter="data")
            else:
                tar.extractall(path=staged, members=members)
        manifest = _verify_staged_snapshot(staged)
        job_id = f"rst_{secrets.token_hex(8)}"
        with guard(destination):
            receipt = activate(
                destination, staged, job_id=job_id,
                backup_id=backup_id or f"bk_{bundle_hash[:16]}", manifest=manifest,
            )

    return {
        "status": "success",
        "restored_to": str(destination),
        "files_restored": receipt["files_restored"],
        "bundle_sha256": bundle_hash,
        "manifest": manifest,
        "restore_job_id": job_id,
        "activation_status": receipt["status"],
        "tools_rebound": [],
        "binding_required": True,
        "host_readback_verified": False,
        "restored_at": _now_iso(),
    }
