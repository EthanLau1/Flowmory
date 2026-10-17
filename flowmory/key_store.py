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
import hashlib
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SERVICE_NAME = "flowmory"
KEY_TTL = 3600


@dataclass(frozen=True)
class _SessionKey:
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


def _vaults_dir(root: Path) -> Path:
    p = root / "state" / "vaults"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _decode_stored_key(value: str) -> bytes:
    try:
        key = base64.b64decode(value, validate=True)
        if len(key) != 32:
            raise ValueError("invalid length")
        return key
    except (ValueError, TypeError):
        raise KeyStorageError("Invalid stored vault key; use your saved recovery code for recovery.") from None


def _legacy_keys(root: Path) -> tuple[Path, dict[str, str]]:
    path = root / "state" / "vaults" / ".keychain.json"
    if path.is_symlink() or path.parent.resolve() != root.resolve() / "state" / "vaults":
        raise KeyStorageError("Unsafe legacy key storage path; migration was refused.")
    if not path.exists():
        return path, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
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
    path, data = _legacy_keys(root)
    if vault_id not in data:
        return
    if _decode_stored_key(data[vault_id]) != root_key:
        raise KeyStorageError("Keychain and legacy keys conflict; migration was refused.")
    del data[vault_id]
    temporary = None
    try:
        fd, name = tempfile.mkstemp(prefix=".keychain-migrate-", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        # mkstemp creates mode 0600 before any credential bytes are written.
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        raise KeyStorageError("Legacy key migration could not finish; the legacy entry was retained. Retry migration.") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                raise KeyStorageError("Legacy key migration left a protected temporary file; correct storage permissions.") from None


def _save_key_to_storage(root: Path, vault_id: str, root_key: bytes) -> None:
    if len(root_key) != 32:
        raise ValueError("Root key R must be exactly 32 bytes")
    with _STORAGE_LOCK:
        backend = _system_keyring()
        _, legacy = _legacy_keys(root)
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
        backend = _system_keyring()
        stored = _read_system_key(backend, vault_id)
        _, legacy = _legacy_keys(root)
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

    _save_key_to_storage(root, vault_id, root_key_R)

    meta = {
        "vault_id": vault_id,
        "key_version": 1,
        "recovery_verified": False,
        "created_at": _now_iso(),
        "crypto_suite": "flowmory-aes256-gcm-hkdf-sha256-v1",
    }
    meta_path = _vaults_dir(root) / f"{vault_id}.meta.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    return {
        "vault_id": vault_id,
        "key_version": 1,
        "recovery_code": recovery_code,
        "recovery_verified": False,
    }


def get_vault_status(root: Path, vault_id: str | None = None) -> dict[str, Any]:
    """Check status of vault."""
    v_dir = _vaults_dir(root)
    if not vault_id:
        meta_files = list(v_dir.glob("vlt_*.meta.json"))
        if not meta_files:
            return {
                "has_vault": False,
                "initialized": False,
                "is_unlocked": False,
                "unlocked": False,
            }
        meta_path = meta_files[0]
    else:
        meta_path = v_dir / f"{vault_id}.meta.json"

    if not meta_path.is_file():
        return {
            "has_vault": False,
            "initialized": False,
            "is_unlocked": False,
            "unlocked": False,
        }

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    v_id = meta["vault_id"]
    with _KEY_LOCK:
        _prune_keys()
        is_unlocked = any(key.vault_id == v_id for key in _SESSION_KEYS.values())
    return {
        "has_vault": True,
        "initialized": True,
        "vault_id": v_id,
        "key_version": meta.get("key_version", 1),
        "recovery_verified": meta.get("recovery_verified", False),
        "is_unlocked": is_unlocked,
        "unlocked": is_unlocked,
    }


def verify_recovery(root: Path, vault_id: str, recovery_code: str) -> dict[str, Any]:
    """Verify recovery code matches root key R for the given vault."""
    decoded_key = decode_recovery_code(recovery_code)
    stored_key = _load_key_from_storage(root, vault_id)
    if not stored_key or stored_key != decoded_key:
        raise ValueError("Recovery code does not match vault root key")

    meta_path = _vaults_dir(root) / f"{vault_id}.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["recovery_verified"] = True
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    return {"vault_id": vault_id, "recovery_verified": True}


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

        try:
            stored_key = _load_key_from_storage(root, vault_id)
        except KeyStorageUnavailable:
            stored_key = None
            key_storage = "session-only"
        if stored_key is not None:
            # Existing key found: reject overwrite if mismatched
            if stored_key != root_key:
                raise ValueError("Recovery code does not match the existing vault root key")
        else:
            # Clean machine recovery: verify against existing backups if present
            v_backups = list((root / "state" / "vault" / "backups").glob("*.flowmory3"))
            if v_backups:
                can_decrypt = False
                from flowmory import backup as bk

                for bp in v_backups:
                    try:
                        bk.decrypt_format3(bp.read_bytes(), root_key)
                        can_decrypt = True
                        break
                    except Exception:  # noqa: BLE001, S112 - reject packages without logging key material.
                        continue
                if not can_decrypt:
                    raise ValueError("Recovery code cannot decrypt existing backup packages for this vault")
            if key_storage != "session-only":
                try:
                    _save_key_to_storage(root, vault_id, root_key)
                except KeyStorageUnavailable:
                    key_storage = "session-only"
    else:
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
            vault_id, root_key, session_wallet or "", session_id, time.monotonic() + lifetime)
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


def get_root_key(key_handle: str, session_wallet: str | None = None) -> bytes:
    """Retrieve raw root key R in-memory for internal crypto operations, verifying session binding."""
    with _KEY_LOCK:
        _prune_keys()
        key = _SESSION_KEYS.get(key_handle)
        if key is None:
            raise ValueError("Invalid or expired key handle. Please unlock vault.")
        if session_wallet and key.wallet and key.wallet != session_wallet:
            raise PermissionError("Key handle is not authorized for the current session")
        return key.root_key


def lock_vault(key_handle: str) -> None:
    """Clear in-memory key handle."""
    with _KEY_LOCK:
        _SESSION_KEYS.pop(key_handle, None)
        _schedule_expiry()
