"""Verified wallet sessions and ephemeral, workspace-bound local sessions."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any, Iterator

from flowmory import key_store
from flowmory.api_error import ApiError

AUTH_FILE = "state/wallet-auth.json"
NONCE_TTL = 300
SESSION_TTL = key_store.KEY_TTL
LOCAL_AUTH_ENABLED = True
_LOCK = threading.RLock()
_LOCAL_SESSIONS: dict[str, dict] = {}
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def verifier_available() -> bool:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        return Ed25519PublicKey is not None
    except ImportError:
        return False


def _public_key(address: str) -> bytes:
    if not 32 <= len(address) <= 44 or any(c not in _BASE58 for c in address):
        raise ValueError("Invalid Solana wallet address")
    value = 0
    for c in address:
        value = value * 58 + _BASE58.index(c)
    raw = b"\0" * (len(address) - len(address.lstrip("1")))
    raw += value.to_bytes((value.bit_length() + 7) // 8, "big")
    if len(raw) != 32:
        raise ValueError("Wallet public key must contain 32 bytes")
    return raw


def _load(root: Path) -> dict:
    path = root / AUTH_FILE
    if path.is_symlink():
        raise PermissionError("Wallet state cannot be a symlink")
    if not path.exists():
        return {"nonces": {}, "sessions": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(data.get(k), dict) for k in ("nonces", "sessions")):
        raise ValueError("Invalid wallet session store")
    return data


def _save(root: Path, data: dict) -> None:
    path = root / AUTH_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _prune(data: dict) -> None:
    now = time.time()
    for key in ("nonces", "sessions"):
        data[key] = {k: v for k, v in data[key].items() if v.get("exp", 0) > now}


def _fields(body: Any) -> dict:
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object")
    return body


def handle_wallet_nonce(root: Path, body: Any) -> dict:
    if not verifier_available():
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_WALLET_DEPENDENCY", "Install flowmory[wallet] to enable wallet login")
    address = str(_fields(body).get("address", "")).strip()
    _public_key(address)
    expiry = int(time.time()) + NONCE_TTL
    message = f"Flowmory wallet login\nAddress: {address}\nExpires: {expiry}\nNonce: {secrets.token_hex(32)}"
    with _LOCK:
        data = _load(root)
        _prune(data)
        if len(data["nonces"]) >= 1000:
            raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, "E_NONCE_LIMIT", "Too many pending wallet challenges")
        data["nonces"][address] = {"message": message, "exp": expiry}
        _save(root, data)
    return {"nonce": message, "expires_at": expiry}


def handle_wallet_verify(root: Path, body: Any) -> dict:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_WALLET_DEPENDENCY", "Install flowmory[wallet] to enable wallet login") from exc
    fields = _fields(body)
    address = str(fields.get("address", "")).strip()
    raw_key = _public_key(address)
    message = str(fields.get("nonce", ""))
    try:
        signature = bytes.fromhex(str(fields.get("signature", "")))
    except ValueError as exc:
        raise ValueError("Signature must be hexadecimal") from exc
    if len(signature) != 64:
        raise ValueError("Signature must contain 64 bytes")
    with _LOCK:
        data = _load(root)
        _prune(data)
        challenge = data["nonces"].get(address)
        if not challenge or challenge["message"] != message:
            raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NONCE", "Challenge expired, already used or mismatched")
        try:
            Ed25519PublicKey.from_public_bytes(raw_key).verify(signature, message.encode("utf-8"))
        except InvalidSignature as exc:
            raise ApiError(HTTPStatus.UNAUTHORIZED, "E_SIGNATURE", "Invalid wallet signature") from exc
        del data["nonces"][address]
        token = secrets.token_urlsafe(32)
        data["sessions"][hashlib.sha256(token.encode()).hexdigest()] = {
            "wallet": address, "exp": time.time() + SESSION_TTL, "owner_access": 1,
        }
        _save(root, data)
    return {"token": token, "wallet": address, "principal": address, "kind": "wallet", "expires_in": SESSION_TTL}


def verify_wallet_derivation_signature(wallet: str, signature_hex: str) -> bytes:
    """Verify that signature_hex is a valid Ed25519 signature by wallet over its derivation message."""
    from flowmory import backup

    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise ApiError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "E_WALLET_DEPENDENCY",
            "Install flowmory[wallet] to enable wallet key derivation",
        ) from exc
    address = str(wallet or "").strip()
    raw_key = _public_key(address)
    try:
        signature = bytes.fromhex(str(signature_hex or "").strip())
    except ValueError as exc:
        raise ValueError("Signature must be hexadecimal") from exc
    if len(signature) != 64:
        raise ValueError("Signature must contain 64 bytes")
    message = backup.get_derivation_message(address)
    try:
        Ed25519PublicKey.from_public_bytes(raw_key).verify(signature, message.encode("utf-8"))
    except InvalidSignature as exc:
        raise ApiError(
            HTTPStatus.UNAUTHORIZED,
            "E_SIGNATURE",
            "Invalid wallet derivation signature for the active wallet",
        ) from exc
    return signature


def handle_local(root: Path, body: Any) -> dict:
    if not LOCAL_AUTH_ENABLED:
        raise ApiError(HTTPStatus.BAD_REQUEST, "E_AUTH_ADAPTER", "This product requires verified wallet authentication")
    if _fields(body):
        raise ValueError("Local session creation expects an empty JSON object")
    resolved_root = Path(root).resolve()
    from flowmory.user_scope import ensure_user_scope

    try:
        ensure_user_scope(resolved_root)
    except ValueError as exc:
        raise ApiError(HTTPStatus.FORBIDDEN, "E_USER_SCOPE", str(exc)) from exc
    current_uid = os.getuid()
    if resolved_root.exists() and resolved_root.stat().st_uid != current_uid:
        raise ApiError(HTTPStatus.FORBIDDEN, "E_USER_SCOPE", "Workspace belongs to another system user")
    token = "local_" + secrets.token_urlsafe(32)
    principal = "local:" + secrets.token_hex(16)
    with _LOCK:
        now = time.time()
        for digest in list(_LOCAL_SESSIONS):
            if _LOCAL_SESSIONS[digest]["exp"] <= now:
                del _LOCAL_SESSIONS[digest]
        if len(_LOCAL_SESSIONS) >= 1000:
            raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, "E_SESSION_LIMIT", "Too many local sessions")
        _LOCAL_SESSIONS[hashlib.sha256(token.encode()).hexdigest()] = {
            "wallet": principal,
            "root": str(resolved_root),
            "os_uid": current_uid,
            "exp": now + SESSION_TTL,
        }
    return {"token": token, "wallet": principal, "principal": principal, "kind": "local", "expires_in": SESSION_TTL}


def _require_session(root: Path, auth_header: str) -> tuple[dict, str, tuple[str, str]]:
    if not auth_header.startswith("Bearer "):
        raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Session required")
    token = auth_header[7:].strip()
    digest = hashlib.sha256(token.encode()).hexdigest()
    session_id = (str(root.resolve()), digest)
    with _LOCK:
        if token.startswith("local_"):
            session = _LOCAL_SESSIONS.get(digest)
            if session and (
                session["root"] != str(root.resolve())
                or session.get("os_uid") != os.getuid()
            ):
                raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Local session expired or invalid")
            if not session or session["exp"] <= time.time():
                key_store.lock_session(session_id)
                _LOCAL_SESSIONS.pop(digest, None)
                raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Local session expired or invalid")
            return session, "local", session_id
        session = _load(root)["sessions"].get(digest)
    if not session or session.get("owner_access") != 1 or session.get("exp", 0) <= time.time():
        key_store.lock_session(session_id)
        raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Wallet session expired")
    return session, "wallet", session_id


def handle_me(root: Path, body: Any = None, auth_header: str = "") -> dict:
    session, kind, _ = _require_session(root, auth_header)
    return {"wallet": session["wallet"], "principal": session["wallet"], "kind": kind}


@contextmanager
def vault_unlock_guard(root: Path, auth_header: str) -> Iterator[dict]:
    """Keep session validation and key insertion atomic with logout."""
    with _LOCK:
        session, _, session_id = _require_session(root, auth_header)
        yield {"session_wallet": session["wallet"], "session_id": session_id,
               "expires_at": session["exp"]}


def handle_logout(root: Path, body: Any = None, auth_header: str = "") -> dict:
    if not auth_header.startswith("Bearer "):
        raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Session required")
    token = auth_header[7:].strip()
    if not token:
        raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Session required")
    digest = hashlib.sha256(token.encode()).hexdigest()
    with _LOCK:
        if token.startswith("local_"):
            session = _LOCAL_SESSIONS.get(digest)
            if session and (
                session["root"] != str(root.resolve()) or session.get("os_uid") != os.getuid()
            ):
                raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Invalid local session")
            _LOCAL_SESSIONS.pop(digest, None)
            key_store.lock_session((str(root.resolve()), digest))
            return {"ok": True}
        try:
            data = _load(root)
            if data["sessions"].pop(digest, None) is not None:
                _prune(data)
                _save(root, data)
        finally:
            # A failed auth-store write must still release this session's keys.
            key_store.lock_session((str(root.resolve()), digest))
    return {"ok": True}
