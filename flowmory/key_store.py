"""System Key Store & Vault Management for Flowmory (Format 3).

Follows FUTURE-ENCRYPTION-DESIGN.md:
- 32-byte cryptographically secure random recovery root key R
- Required macOS Keychain storage via the native keyring backend
- 256-bit entropy formatted recovery code with checksum
- Ephemeral in-memory key handles bound to current session
- Fail-closed security: never expose root key R to external APIs or remote networks
"""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SERVICE_NAME = "flowmory"
KEY_TTL = 3600
_VAULT_DIRECTORY = Path("state/vaults")
_VAULT_METADATA_LIMIT = 16 * 1024
_LEGACY_KEYS_LIMIT = 1024 * 1024


@dataclass(frozen=True)
class _SessionKey:
    root: Path
    vault_id: str
    root_key: bytes
    wallet: str
    session_id: tuple[str, str] | None
    deadline: float


_SESSION_KEYS: dict[str, _SessionKey] = {}
_KEY_LOCK = threading.RLock()
_KEY_TIMER: threading.Timer | None = None
_STORAGE_LOCK = threading.RLock()


def _prune_keys() -> None:
    # Call under _KEY_LOCK. Drop references; Python does not guarantee zeroization.
    now = time.monotonic()
    for handle, key in list(_SESSION_KEYS.items()):
        if key.deadline <= now:
            del _SESSION_KEYS[handle]


def _schedule_expiry() -> None:
    # One daemon timer for the entire cache, including when the gateway is idle.
    global _KEY_TIMER
    if _KEY_TIMER is not None:
        _KEY_TIMER.cancel()
        _KEY_TIMER = None
    if _SESSION_KEYS:
        delay = max(0, min(key.deadline for key in _SESSION_KEYS.values()) - time.monotonic())
        _KEY_TIMER = threading.Timer(delay, _expire_keys)
        _KEY_TIMER.daemon = True
        _KEY_TIMER.start()


def _expire_keys() -> None:
    with _KEY_LOCK:
        _prune_keys()
        _schedule_expiry()


def lock_session(session_id: tuple[str, str]) -> None:
    """Revoke every handle issued to one workspace/authentication token."""
    with _KEY_LOCK:
        for handle, key in list(_SESSION_KEYS.items()):
            if key.session_id == session_id:
                del _SESSION_KEYS[handle]
        _schedule_expiry()


class KeyStorageError(RuntimeError):
    """Secure storage or legacy migration failed; never fall back to a local key file."""


class KeyStorageUnavailable(KeyStorageError):
    """The OS credential store cannot be accessed in this environment."""


def _system_keyring():
    # Bypass configurable plugin selection: plaintext/null backends are not secure storage.
    try:
        if sys.platform != "darwin":
            raise RuntimeError("unsupported platform")
        from keyring.backends.macOS import Keyring

        return Keyring()
    except Exception:  # noqa: BLE001 - fail closed across optional native backend import/init.
        raise KeyStorageUnavailable(
            "macOS Keychain is unavailable. Install the backup extra, unlock Keychain, and retry."
        ) from None


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _metadata_path(vault_id: str) -> Path:
    if not isinstance(vault_id, str) or not vault_id.startswith("vlt_") or Path(vault_id).name != vault_id:
        raise ValueError("Vault ID is invalid")
    return _VAULT_DIRECTORY / f"{vault_id}.meta.json"


def _read_vault_metadata(root: Path, vault_id: str) -> dict[str, Any] | None:
    from flowmory.backup import _read_snapshot_file

    path = root.resolve() / _metadata_path(vault_id)
    try:
        meta = json.loads(_read_snapshot_file(path, max_bytes=_VAULT_METADATA_LIMIT))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError("Vault metadata cannot be verified") from exc
    if (not isinstance(meta, dict) or meta.get("vault_id") != vault_id
            or type(meta.get("recovery_verified", False)) is not bool):
        raise ValueError("Vault metadata is invalid")
    return meta


def _write_vault_metadata(root: Path, meta: dict[str, Any], *, immutable: bool = False) -> None:
    from flowmory.publication import _write_bytes

    _write_bytes(root.resolve(), _metadata_path(meta["vault_id"]),
                 json.dumps(meta, indent=2).encode("utf-8"), immutable=immutable)


def _decode_stored_key(value: str) -> bytes:
    try:
        key = base64.b64decode(value, validate=True)
        if len(key) != 32:
            raise ValueError("invalid length")
        return key
    except (ValueError, TypeError):
        raise KeyStorageError("Invalid stored vault key; use your saved recovery code for recovery.") from None


def _legacy_keys(root: Path) -> tuple[Path, dict[str, str]]:
    from flowmory.backup import _read_snapshot_file

    path = _VAULT_DIRECTORY / ".keychain.json"
    try:
        data = json.loads(_read_snapshot_file(root.resolve() / path, max_bytes=_LEGACY_KEYS_LIMIT))
    except FileNotFoundError:
        return path, {}
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise KeyStorageError("Unsafe legacy key storage path; migration was refused.") from None
        raise KeyStorageError("Legacy key storage cannot be read; repair it or use recovery elsewhere.") from None
    except ValueError:
        raise KeyStorageError("Legacy key storage cannot be read; repair it or use recovery elsewhere.") from None
    if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
        raise KeyStorageError("Invalid legacy key storage; migration was refused.")
    return path, data


def _read_system_key(backend, vault_id: str) -> bytes | None:
    try:
        value = backend.get_password(SERVICE_NAME, vault_id)
    except Exception:  # noqa: BLE001 - normalize backend failures without exposing credentials.
        raise KeyStorageUnavailable("macOS Keychain could not be read. Unlock Keychain and retry.") from None
    return _decode_stored_key(value) if value is not None else None


def _write_system_key(backend, vault_id: str, root_key: bytes) -> None:
    try:
        backend.set_password(SERVICE_NAME, vault_id, base64.b64encode(root_key).decode("ascii"))
    except Exception:  # noqa: BLE001 - normalize backend failures without exposing credentials.
        raise KeyStorageUnavailable("macOS Keychain could not save the key. Unlock Keychain and retry.") from None
    if _read_system_key(backend, vault_id) != root_key:
        raise KeyStorageError("macOS Keychain did not verify the saved key; retry after repairing Keychain.")


def _remove_legacy_key(root: Path, vault_id: str, root_key: bytes) -> None:
    from flowmory.publication import _write_bytes

    path, data = _legacy_keys(root)
    if vault_id not in data:
        return
    if _decode_stored_key(data[vault_id]) != root_key:
        raise KeyStorageError("Keychain and legacy keys conflict; migration was refused.")
    del data[vault_id]
    try:
        _write_bytes(root.resolve(), path, json.dumps(data, indent=2).encode("utf-8"))
    except (OSError, ValueError):
        raise KeyStorageError("Legacy key migration could not be confirmed. Retry migration.") from None


def _save_key_to_storage(root: Path, vault_id: str, root_key: bytes) -> None:
    if len(root_key) != 32:
        raise ValueError("Root key R must be exactly 32 bytes")
    with _STORAGE_LOCK:
        _, legacy = _legacy_keys(root)
        backend = _system_keyring()
        if vault_id in legacy and _decode_stored_key(legacy[vault_id]) != root_key:
            raise KeyStorageError("Keychain and legacy keys conflict; migration was refused.")
        stored = _read_system_key(backend, vault_id)
        if stored is not None and stored != root_key:
            raise KeyStorageError("Existing Keychain key conflicts with the supplied vault key.")
        if stored is None:
            _write_system_key(backend, vault_id, root_key)
        _remove_legacy_key(root, vault_id, root_key)


def _load_key_from_storage(root: Path, vault_id: str) -> bytes | None:
    with _STORAGE_LOCK:
        _, legacy = _legacy_keys(root)
        backend = _system_keyring()
        stored = _read_system_key(backend, vault_id)
        if vault_id in legacy:
            legacy_key = _decode_stored_key(legacy[vault_id])
            if stored is not None and stored != legacy_key:
                raise KeyStorageError("Keychain and legacy keys conflict; migration was refused.")
            if stored is None:
                _write_system_key(backend, vault_id, legacy_key)
            _remove_legacy_key(root, vault_id, legacy_key)
            return legacy_key
        return stored


def encode_recovery_code(root_key_R: bytes) -> str:
    """Encode 32-byte R into formatted recovery code preserving 256 bits of entropy."""
    if len(root_key_R) != 32:
        raise ValueError("Root key R must be exactly 32 bytes")
    checksum = hashlib.sha256(b"flowmory-rc-v1:" + root_key_R).hexdigest()[:8]
    b32_str = base64.b32encode(root_key_R).decode("ascii").rstrip("=")
    # Group in chunks of 8 for human readability
    chunks = [b32_str[i : i + 8] for i in range(0, len(b32_str), 8)]
    return f"LWM1-{'-'.join(chunks)}-{checksum.upper()}"


def decode_recovery_code(code_str: str) -> bytes:
    """Decode and verify recovery code, returning 32-byte root key R."""
    clean = code_str.strip().upper().replace(" ", "")
    parts = clean.split("-")
    if len(parts) < 3 or parts[0] != "LWM1":
        raise ValueError("Invalid recovery code format: must start with LWM1")
    checksum = parts[-1]
    b32_body = "".join(parts[1:-1])
    # Pad base32 string to multiple of 8
    pad_len = (8 - (len(b32_body) % 8)) % 8
    b32_padded = b32_body + ("=" * pad_len)
    try:
        raw_key = base64.b32decode(b32_padded)
    except Exception as exc:
        raise ValueError("Invalid recovery code encoding") from exc

    if len(raw_key) != 32:
        raise ValueError("Decoded key length mismatch (expected 32 bytes)")

    expected_checksum = hashlib.sha256(b"flowmory-rc-v1:" + raw_key).hexdigest()[:8].upper()
    if checksum != expected_checksum:
        raise ValueError("Recovery code checksum mismatch")
    return raw_key


def create_vault(root: Path) -> dict[str, Any]:
    """Generate a new random root key R, store in keychain, and return recovery code."""
    root_key_R = secrets.token_bytes(32)
    vault_id = f"vlt_{hashlib.sha256(root_key_R).hexdigest()[:12]}"
    recovery_code = encode_recovery_code(root_key_R)

    if _read_vault_metadata(root, vault_id) is not None:
        raise KeyStorageError("Vault metadata for this identifier already exists")
    _save_key_to_storage(root, vault_id, root_key_R)

    meta = {
        "vault_id": vault_id,
        "key_version": 1,
        "recovery_verified": False,
        "created_at": _now_iso(),
        "crypto_suite": "flowmory-aes256-gcm-hkdf-sha256-v1",
    }
    _write_vault_metadata(root, meta, immutable=True)

    return {
        "vault_id": vault_id,
        "key_version": 1,
        "recovery_code": recovery_code,
        "recovery_verified": False,
    }


def get_vault_status(root: Path, vault_id: str | None = None, *,
                     session_id: tuple[str, str] | None = None) -> dict[str, Any]:
    """Read bounded metadata and report only the caller's in-memory key state."""
    from flowmory.publication import _directory

    root = root.resolve()
    try:
        if vault_id is None:
            descriptor = _directory(root, _VAULT_DIRECTORY)
            try:
                with os.scandir(descriptor) as entries:
                    names = sorted(entry.name for entry in entries
                                   if entry.name.startswith("vlt_") and entry.name.endswith(".meta.json"))
            finally:
                os.close(descriptor)
            if not names:
                raise FileNotFoundError()
            vault_id = names[0].removesuffix(".meta.json")
        meta = _read_vault_metadata(root, vault_id)
        if meta is None:
            raise FileNotFoundError()
    except FileNotFoundError:
        return {
            "has_vault": False,
            "initialized": False,
            "is_unlocked": False,
            "unlocked": False,
        }

    with _KEY_LOCK:
        _prune_keys()
        is_unlocked = any(key.root == root and key.vault_id == vault_id and key.session_id == session_id
                          for key in _SESSION_KEYS.values())
    return {
        "has_vault": True,
        "initialized": True,
        "vault_id": vault_id,
        "key_version": meta.get("key_version", 1),
        "recovery_verified": meta.get("recovery_verified", False),
        "is_unlocked": is_unlocked,
        "unlocked": is_unlocked,
    }


def verify_recovery(root: Path, vault_id: str, recovery_code: str) -> dict[str, Any]:
    """Verify recovery code matches root key R for the given vault."""
    decoded_key = decode_recovery_code(recovery_code)
    expected_vault_id = f"vlt_{hashlib.sha256(decoded_key).hexdigest()[:12]}"
    if not vault_id or vault_id != expected_vault_id:
        raise ValueError("Recovery code does not belong to the specified vault")
    meta = _read_vault_metadata(root, vault_id)
    if meta is None:
        raise ValueError("Vault metadata not found")

    if not meta.get("recovery_verified"):
        stored_key = _load_key_from_storage(root, vault_id)
        if not stored_key or stored_key != decoded_key:
            raise ValueError("Recovery code does not match vault root key")
        meta["recovery_verified"] = True
        _write_vault_metadata(root, meta)
        return {"vault_id": vault_id, "recovery_verified": True}

    try:
        stored_key = _load_key_from_storage(root, vault_id)
    except KeyStorageUnavailable:
        stored_key = None
    if stored_key is not None and stored_key != decoded_key:
        raise ValueError("Recovery code does not match vault root key")
    if stored_key is None:
        _verify_existing_backup_key(root, vault_id, decoded_key)
    return {"vault_id": vault_id, "recovery_verified": True}


def _verify_existing_backup_key(root: Path, vault_id: str, root_key: bytes) -> None:
    from flowmory import backup
    from flowmory.publication import _directory

    root = root.resolve()
    relative = backup.BACKUP_INDEX.parent / "backups"
    try:
        descriptor = _directory(root, relative)
    except FileNotFoundError:
        return
    try:
        with os.scandir(descriptor) as entries:
            names = {entry.name for entry in entries}
    finally:
        os.close(descriptor)
    packages = sorted(name for name in names if name.endswith((".flowmory3", ".enc")))
    if not packages:
        return
    records = {row["backup_id"]: row for row in backup.backup_catalog(
        root, verify_indexed_packages=False)["backups"]}
    checked = set()
    needs_proof = any(name.endswith(".flowmory3") or f"{name.rsplit('.', 1)[0]}.meta.json" in names
                      for name in packages)
    for name in packages:
        identifier = name.rsplit(".", 1)[0]
        try:
            if record := records.get(identifier):
                if identifier in checked:
                    continue
                checked.add(identifier)
                package, _ = backup.read_saved_package(
                    root, record, format3_only=True, allow_unverified_legacy=True)
            elif f"{identifier}.meta.json" not in names:
                # Unindexed historical files need authentication with the original key.
                package = backup._read_snapshot_file(root / relative / name,
                                                     max_bytes=backup._RESTORABLE_PACKAGE_LIMIT)
                if name.endswith(".enc") and not package.startswith(b"LWM3"):
                    continue  # Pre-Format 3 files use a separate recovery path.
            else:
                continue
            needs_proof = True
            _, header = backup.decrypt_format3(package, root_key)
            if header.get("vault_id") == vault_id:
                return
        except (OSError, KeyError, TypeError, ValueError):
            continue
    if needs_proof:
        raise ValueError("Recovery code cannot decrypt existing backup packages for this vault")


def unlock_vault(
    root: Path,
    vault_id: str,
    recovery_code: str | None = None,
    *,
    session_wallet: str | None = None,
    session_id: tuple[str, str] | None = None,
    expires_at: float | None = None,
) -> dict[str, Any]:
    """Unlock vault using Keychain or supplied recovery code, returning ephemeral key_handle."""
    root_key = None
    key_storage = "macos-keychain"
    if recovery_code:
        root_key = decode_recovery_code(recovery_code)
        # 1. Verify recovery code belongs to the specified vault_id if given
        expected_vault_id = f"vlt_{hashlib.sha256(root_key).hexdigest()[:12]}"
        if vault_id and vault_id != expected_vault_id:
            raise ValueError(f"Recovery code does not belong to vault {vault_id}")

        vault_id = expected_vault_id
        meta = _read_vault_metadata(root, vault_id)
        try:
            stored_key = _load_key_from_storage(root, vault_id)
        except KeyStorageUnavailable:
            stored_key = None
            key_storage = "session-only"
        if stored_key is not None:
            # Existing key found: reject overwrite if mismatched
            if stored_key != root_key:
                raise ValueError("Recovery code does not match the existing vault root key")
            if meta is not None and not meta.get("recovery_verified"):
                meta["recovery_verified"] = True
                _write_vault_metadata(root, meta)
        else:
            # Clean machine recovery: verify against existing backups if present
            _verify_existing_backup_key(root, vault_id, root_key)
            if key_storage != "session-only":
                try:
                    _save_key_to_storage(root, vault_id, root_key)
                except KeyStorageUnavailable:
                    key_storage = "session-only"
    else:
        meta = _read_vault_metadata(root, vault_id)
        if meta is not None and not meta.get("recovery_verified"):
            raise ValueError("Cannot unlock vault without verifying recovery code first")
        root_key = _load_key_from_storage(root, vault_id)

    if not root_key:
        raise ValueError("Cannot unlock vault: key not found in storage and no recovery code provided")

    key_handle = secrets.token_hex(16)
    with _KEY_LOCK:
        lifetime = KEY_TTL if expires_at is None else min(KEY_TTL, expires_at - time.time())
        if lifetime <= 0:
            raise ValueError("Session expired. Please enable access again.")
        _prune_keys()
        _SESSION_KEYS[key_handle] = _SessionKey(
            root.resolve(), vault_id, root_key, session_wallet or "", session_id, time.monotonic() + lifetime)
        _schedule_expiry()
    result = {
        "vault_id": vault_id,
        "key_handle": key_handle,
        "key_state": "unlocked",
        "key_storage": key_storage,
    }
    if key_storage == "session-only":
        result["storage_warning"] = (
            "macOS Keychain is unavailable; unlock again with your recovery code after locking or restarting."
        )
    return result


def get_vault_key(root: Path, key_handle: str, *, session_id: tuple[str, str] | None = None,
                  session_wallet: str | None = None, vault_id: str | None = None) -> _SessionKey:
    """Resolve the issued vault and key together, within the caller's scope."""
    with _KEY_LOCK:
        _prune_keys()
        key = _SESSION_KEYS.get(key_handle) if isinstance(key_handle, str) else None
        if key is None:
            raise ValueError("Invalid or expired key handle. Please unlock vault.")
        if key.root != root.resolve() or key.session_id != session_id or key.wallet != (session_wallet or ""):
            raise PermissionError("Key handle is not authorized for the current session")
        if vault_id is not None and key.vault_id != vault_id:
            raise PermissionError("Key handle belongs to another vault")
        return key


def lock_vault(root: Path, key_handle: str, *, session_id: tuple[str, str] | None = None,
               session_wallet: str | None = None, vault_id: str | None = None) -> None:
    """Check ownership and revoke just this handle under the same lock."""
    with _KEY_LOCK:
        get_vault_key(root, key_handle, session_id=session_id, session_wallet=session_wallet, vault_id=vault_id)
        del _SESSION_KEYS[key_handle]
        _schedule_expiry()
