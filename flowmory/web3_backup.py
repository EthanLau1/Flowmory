"""Encrypt and open Solana Devnet packages in the local gateway."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from flowmory import backup, webauth
from flowmory.api_error import ApiError

DEVNET_GENESIS_HASH = "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"
DEVNET_RPC_URL = "https://api.devnet.solana.com"
MAX_PACKAGE_BYTES = 32768
MAX_PACKAGE_B64_BYTES = ((MAX_PACKAGE_BYTES + 2) // 3) * 4
_MAGIC = b"FMWEB3V1"
_SALT_BYTES = 32
_HEADER_BYTES = len(_MAGIC) + _SALT_BYTES
_VAULT_ID = "vlt_flowmory_web3"
# Snapshot activation swaps data directories. Keep this machine-local key
# outside those directories and outside the export's file set.
_DRAFT_KEY = Path(".web3-draft-key")
_DRAFT_FIELDS = ("wallet", "backup_id", "sha256", "byte_size")
_DRAFT_AUTHORITY_ERROR = (
    "This draft cannot be authorized here. Reconnect the source Flowmory workspace "
    "or cancel the unfinished upload and prepare a fresh backup."
)


def config() -> dict[str, Any]:
    """Return only public configuration. Package operations never perform RPCs."""
    program_id = os.environ.get("FLOWMORY_SOLANA_PROGRAM_ID", "").strip()
    rpc_url = os.environ.get("FLOWMORY_SOLANA_RPC_URL", DEVNET_RPC_URL).strip()
    try:
        program_public_key = webauth._public_key(program_id)
        # Browser wallet transactions must use the official test cluster origin.
        # A custom RPC could lie about genesis and return a mainnet blockhash.
        enabled = any(program_public_key) and rpc_url in {DEVNET_RPC_URL, DEVNET_RPC_URL + "/"}
    except ValueError:
        enabled = False
    return {
        "enabled": enabled,
        "program_id": program_id if enabled else None,
        "rpc_url": DEVNET_RPC_URL,
        "genesis_hash": DEVNET_GENESIS_HASH,
        "max_package_bytes": MAX_PACKAGE_BYTES,
    }


def _signing_message(program_id: str, wallet: str, backup_id: str) -> bytes:
    return (
        "Flowmory chain backup key v1\n"
        f"Network: {DEVNET_GENESIS_HASH}\n"
        f"Program: {program_id}\n"
        f"Wallet: {wallet}\n"
        f"Backup: {backup_id}\n"
        "Purpose: Decrypt this backup locally. This signature is secret."
    ).encode("utf-8")


def derive_root_key(fields: dict[str, Any], program_id: str, salt: bytes) -> bytes:
    """Verify codec 1 Ed25519 signing before deriving a key from both factors."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:
        raise ApiError(
            HTTPStatus.SERVICE_UNAVAILABLE, "E_WALLET_DEPENDENCY",
            "Install flowmory[wallet] to enable wallet backups",
        ) from exc

    backup_id = fields.get("backup_id")
    wallet = fields.get("wallet")
    recovery_code = fields.get("recovery_code")
    signature_hex = fields.get("signature")
    if (not isinstance(backup_id, str) or not re.fullmatch(r"bk_[0-9a-f]{16}", backup_id)
            or backup_id == "bk_0000000000000000"):
        raise ValueError("Invalid wallet backup ID")
    if not isinstance(wallet, str):
        raise ValueError("Invalid wallet public key")
    public_key = webauth._public_key(wallet)
    if not isinstance(recovery_code, str) or not re.fullmatch(r"FW3-[0-9a-f]{64}", recovery_code):
        raise ValueError("Invalid wallet backup recovery code")
    if not isinstance(signature_hex, str) or not re.fullmatch(r"[0-9a-f]{128}", signature_hex):
        raise ValueError("Invalid wallet backup signature")
    message = _signing_message(program_id, wallet, backup_id)
    signature = bytes.fromhex(signature_hex)
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
    except InvalidSignature as exc:
        raise ApiError(HTTPStatus.UNAUTHORIZED, "E_SIGNATURE", "Invalid wallet backup signature") from exc
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=message).derive(
        bytes.fromhex(recovery_code[4:]) + signature
    )


def package_snapshot(
    build_tar: Callable[[], bytes], fields: dict[str, Any], program_id: str
) -> dict[str, Any]:
    """Package after validating both factors. Return ciphertext without saving a job."""
    salt = secrets.token_bytes(_SALT_BYTES)
    root_key = derive_root_key(fields, program_id, salt)
    tar_bytes = build_tar()
    backup_id = fields["backup_id"]
    encrypted, _ = backup.encrypt_format3(tar_bytes, root_key, vault_id=_VAULT_ID, snapshot_id=backup_id)
    package = _MAGIC + salt + encrypted
    if len(package) > MAX_PACKAGE_BYTES:
        raise ApiError(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "E_WEB3_BACKUP_LIMIT",
            "The complete encrypted wallet backup exceeds the 32 KiB limit",
        )
    return {
        "backup_id": backup_id,
        "package_b64": base64.b64encode(package).decode("ascii"),
        "sha256": hashlib.sha256(package).hexdigest(),
        "byte_size": len(package),
    }


def _draft_key(root: Path, *, create: bool = False) -> bytes:
    try:
        with backup._snapshot_stream(root / _DRAFT_KEY) as (stream, info):
            if info.st_mode & 0o077 or info.st_uid != os.getuid():
                raise ValueError("Wallet draft key is not private to the local owner")
            key = stream.read(33)
    except FileNotFoundError:
        if not create:
            raise
        from flowmory.publication import _write_bytes

        key = secrets.token_bytes(32)
        _write_bytes(root, _DRAFT_KEY, key, immutable=True)
    if len(key) != 32:
        raise ValueError("Invalid wallet draft key")
    return key


def _draft_state(root: Path, *, selection: bool = False) -> list[Any]:
    from flowmory import collection, project_id

    excluded, forgotten, paused = backup._snapshot_withdrawals(root)
    from flowmory.decision_store import LEDGER, AUTH, stamp, _read, backup_guards
    from flowmory.decision_state import digest
    from flowmory.memory_federation import RELEASE_PATH
    state = [excluded, sorted(forgotten), sorted(paused),
            collection._inputs_digest(root, collection._config(root)),
            project_id.active_workspace_bindings(root)]
    if os.path.lexists(root / LEDGER) or os.path.lexists(root / AUTH):
        index, reason = backup_guards(root)
        if selection and reason:
            raise ValueError(reason)
        # A degraded full draft must never match a healthy or selective proof.
        proof = digest(['review-only', reason, index]) if reason else digest(index)
        state.extend([stamp(root), _read(root, RELEASE_PATH, {}).get("release_id"), proof])
    return state


def _draft_authenticator(key: bytes, state: list[Any], fields: dict[str, Any], program_id: str) -> str:
    payload = ["flowmory-web3-draft-v1", DEVNET_GENESIS_HASH, program_id,
               [fields[name] for name in _DRAFT_FIELDS], state]
    return hmac.digest(key, json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(), "sha256").hex()


def prepare_draft(
    root: Path, build_tar: Callable[[], bytes], fields: dict[str, Any], program_id: str
) -> dict[str, Any]:
    """Bind ciphertext to the authorization checked by the source runtime."""
    try:
        authority = _draft_state(root, selection="selection" in fields)
    except (OSError, ValueError) as exc:
        raise ApiError(HTTPStatus.CONFLICT, "E_WEB3_DRAFT_AUTHORITY", _DRAFT_AUTHORITY_ERROR) from exc
    package = package_snapshot(build_tar, fields, program_id)
    try:
        if _draft_state(root, selection="selection" in fields) != authority:
            raise ValueError("Source authorization changed during packaging")
        key = _draft_key(root, create=True)
    except (OSError, ValueError) as exc:
        raise ApiError(HTTPStatus.CONFLICT, "E_WEB3_DRAFT_AUTHORITY", _DRAFT_AUTHORITY_ERROR) from exc
    return {**package, "draft_authority": _draft_authenticator(
        key, authority, {**package, "wallet": fields["wallet"]}, program_id,
    )}


def require_draft_authority(root: Path, fields: dict[str, Any], program_id: str) -> dict[str, bool]:
    """Verify small metadata against live authorization without reading ciphertext."""
    proof = fields.get("draft_authority")
    identity = fields.get("backup_id")
    digest = fields.get("sha256")
    wallet = fields.get("wallet")
    size = fields.get("byte_size")
    try:
        if (set(fields) != {*_DRAFT_FIELDS, "draft_authority"}
                or not isinstance(proof, str) or not re.fullmatch(r"[0-9a-f]{64}", proof)
                or not isinstance(identity, str) or not re.fullmatch(r"bk_[0-9a-f]{16}", identity)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not isinstance(wallet, str) or not 32 <= len(wallet) <= 44
                or type(size) is not int or not _HEADER_BYTES < size <= MAX_PACKAGE_BYTES):
            raise ValueError("Invalid wallet draft metadata")
        expected = _draft_authenticator(_draft_key(root), _draft_state(root), fields, program_id)
        if not hmac.compare_digest(proof, expected):
            raise ValueError("Wallet draft authority no longer matches")
    except (OSError, ValueError) as exc:
        raise ApiError(HTTPStatus.CONFLICT, "E_WEB3_DRAFT_AUTHORITY", _DRAFT_AUTHORITY_ERROR) from exc
    return {"authorized": True}


def decrypt_snapshot(fields: dict[str, Any], program_id: str) -> bytes:
    """Validate the complete package before exposing tar bytes to the restore helper."""
    encoded = fields.get("package_b64")
    digest = fields.get("sha256")
    if not isinstance(encoded, str) or len(encoded) > MAX_PACKAGE_B64_BYTES:
        raise ValueError("Invalid wallet backup package size")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid wallet backup SHA-256")
    try:
        package = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise ValueError("Invalid wallet backup package encoding") from exc
    if not _HEADER_BYTES < len(package) <= MAX_PACKAGE_BYTES or not package.startswith(_MAGIC):
        raise ValueError("Invalid wallet backup format or size")
    if not secrets.compare_digest(hashlib.sha256(package).hexdigest(), digest):
        raise ValueError("Wallet backup digest does not match")
    root_key = derive_root_key(fields, program_id, package[len(_MAGIC):_HEADER_BYTES])
    try:
        tar_bytes, header = backup.decrypt_format3(package[_HEADER_BYTES:], root_key)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Wallet backup could not be authenticated or decrypted") from exc
    if (header.get("product") != backup.PRODUCT or header.get("vault_id") != _VAULT_ID
            or header.get("snapshot_id") != fields["backup_id"]):
        raise ValueError("Wallet backup identity does not match")
    return tar_bytes


def selection_preview(root, selection, wallet, program):
    """Rebuild the exact bounded payload at both preview and encryption time."""
    from flowmory.decision_store import stamp, _token
    from flowmory.decision_state import encode
    from flowmory.project_export import SELECTION, export
    from flowmory.memory_federation import _load_release

    if not isinstance(selection, dict) or not isinstance(selection.get('keys'), list):
        raise ValueError('Select decision keys')
    webauth._public_key(wallet)
    release = _load_release(root)
    if release.get('status') == 'paused' or not release.get('release_id') or not release.get('decision_stamp'):
        raise ValueError('Republish before selecting decisions')
    content = export(root, selection['project_id'], selection['keys'])
    raw = SELECTION + encode(content['package'])
    identity = [program, DEVNET_GENESIS_HASH, wallet, release['release_id'], stamp(root),
                selection['project_id'], selection['keys'], content['package']['sha256']]
    return raw, dict(confirmation=_token(root, identity), markdown=content['markdown'],
                     byte_size=len(raw), release_id=release['release_id'])


def selection_bytes(root, fields, program):
    selection = fields['selection']
    raw, preview = selection_preview(root, selection, fields['wallet'], program)
    confirmation = selection.get('confirmation')
    if (not isinstance(confirmation, str) or not confirmation.isascii()
            or not hmac.compare_digest(preview['confirmation'], confirmation)):
        raise ApiError(HTTPStatus.CONFLICT, 'E_SELECTION_STALE', 'Preview the selection again')
    return raw
