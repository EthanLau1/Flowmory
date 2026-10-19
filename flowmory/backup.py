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
import secrets
import shutil
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowmory.runtime_lock import runtime_locked

SAFE_DIRS: tuple[str, ...] = ("wiki", "projects", "state", "raw")
EXCLUDE_REL_PATHS: tuple[str, ...] = (
    "state/wallet-auth.json",
    "state/user-scope.json",
    ".DS_Store",
)
# Immutable protocol bytes preserve existing encrypted snapshot compatibility.
# Product naming must not change key derivation or authenticated encryption data.
DERIVATION_SALT: bytes = bytes.fromhex("6c6c6d2d776f726b6d656d2d6261636b75702d7631")
DERIVATION_MESSAGE_TEMPLATE: str = (
    bytes.fromhex("4c4c4d2d576f726b4d656d2064657465726d696e6973746963206261636b7570206b65792064657269766174696f6e2076310a57616c6c65743a207b77616c6c65747d0a507572706f73653a206261636b75702d656e6372797074696f6e").decode("utf-8")
)
MANIFEST_FILENAME: str = "snapshot_manifest.json"
PRODUCT = "flowmory"
EXPORT_FORMAT = PRODUCT + "-format3-v1"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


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
    if norm in EXCLUDE_REL_PATHS:
        return False
    if norm.endswith(".tmp") or ".tmp." in norm:
        return False
    if any(part.startswith(".") and part != "." for part in Path(norm).parts):
        return False
    if "vault" in Path(norm).parts and "backups" in Path(norm).parts:
        # Don't recursively backup old backup bundles
        return False
    return True


@runtime_locked
def create_backup_manifest(root: Path) -> dict[str, Any]:
    """Scan whitelisted SAFE_DIRS and compute a deterministic SHA-256 manifest."""
    root = root.resolve()
    file_hashes: dict[str, str] = {}
    total_bytes = 0
    project_ids: set[str] = set()

    for folder_name in SAFE_DIRS:
        target = root / folder_name
        if not target.exists():
            continue
        if target.is_dir():
            for file_path in sorted(target.rglob("*")):
                if file_path.is_file() and not file_path.is_symlink():
                    rel = str(file_path.relative_to(root)).replace("\\", "/")
                    if not _is_safe_file(rel):
                        continue
                    content = file_path.read_bytes()
                    file_hashes[rel] = hashlib.sha256(content).hexdigest()
                    total_bytes += len(content)
                    if folder_name == "projects":
                        project_ids.add(file_path.parent.name)
        elif target.is_file() and not target.is_symlink():
            rel = folder_name
            if _is_safe_file(rel):
                content = target.read_bytes()
                file_hashes[rel] = hashlib.sha256(content).hexdigest()
                total_bytes += len(content)

    return {
        "manifest_version": 2,
        "product": PRODUCT,
        "created_at": _now_iso(),
        "total_files": len(file_hashes),
        "total_bytes": total_bytes,
        "file_hashes": file_hashes,
        "project_ids": sorted(list(project_ids)),
        "safe_dirs": list(SAFE_DIRS),
    }


@runtime_locked
def create_backup_bundle(root: Path) -> dict[str, Any]:
    """Package SAFE_DIRS into an un-truncated tar.gz bundle with manifest.

    Reads files once into memory to freeze their state, guaranteeing
    the manifest file_hashes match the tar archive contents exactly
    even if files are modified on disk concurrently.
    """
    root = root.resolve()
    file_hashes: dict[str, str] = {}
    total_bytes = 0
    project_ids: set[str] = set()
    frozen_files: dict[str, bytes] = {}

    for folder_name in SAFE_DIRS:
        target = root / folder_name
        if not target.exists():
            continue
        if target.is_dir():
            for file_path in sorted(target.rglob("*")):
                if file_path.is_file() and not file_path.is_symlink():
                    rel = str(file_path.relative_to(root)).replace("\\", "/")
                    if not _is_safe_file(rel):
                        continue
                    try:
                        content = file_path.read_bytes()
                    except (FileNotFoundError, PermissionError):
                        continue
                    frozen_files[rel] = content
                    file_hashes[rel] = hashlib.sha256(content).hexdigest()
                    total_bytes += len(content)
                    if folder_name == "projects":
                        project_ids.add(file_path.parent.name)
        elif target.is_file() and not target.is_symlink():
            rel = folder_name
            if _is_safe_file(rel):
                try:
                    content = target.read_bytes()
                except (FileNotFoundError, PermissionError):
                    continue
                frozen_files[rel] = content
                file_hashes[rel] = hashlib.sha256(content).hexdigest()
                total_bytes += len(content)

    manifest = {
        "manifest_version": 2,
        "product": PRODUCT,
        "created_at": _now_iso(),
        "total_files": len(file_hashes),
        "total_bytes": total_bytes,
        "file_hashes": file_hashes,
        "project_ids": sorted(list(project_ids)),
        "safe_dirs": list(SAFE_DIRS),
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w:gz", compresslevel=9) as tar:
        # Add manifest as the first entry
        ti = tarfile.TarInfo(name=MANIFEST_FILENAME)
        ti.size = len(manifest_bytes)
        ti.mtime = int(time.time())
        ti.mode = 0o644
        tar.addfile(ti, io.BytesIO(manifest_bytes))

        # Add all frozen files
        for rel_path in sorted(frozen_files.keys()):
            content = frozen_files[rel_path]
            ti = tarfile.TarInfo(name=rel_path)
            ti.size = len(content)
            ti.mtime = int(time.time())
            ti.mode = 0o644
            tar.addfile(ti, io.BytesIO(content))

    tar_bytes = bio.getvalue()
    bundle_hash = hashlib.sha256(tar_bytes).hexdigest()
    manifest["bundle_sha256"] = bundle_hash

    return {
        "version": 2,
        "sha256": bundle_hash,
        "byte_size": len(tar_bytes),
        "tar_bytes": tar_bytes,
        "tar_base64": base64.b64encode(tar_bytes).decode("ascii"),
        "manifest": manifest,
        "file_count": manifest["total_files"],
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
    """Encrypt backup bundle and persist to local vault storage."""
    root = root.resolve()
    vault_dir = root / "state" / "vault" / "backups"
    vault_dir.mkdir(parents=True, exist_ok=True)

    bundle_hash = hashlib.sha256(tar_bytes).hexdigest()
    backup_id = f"bk_{bundle_hash[:16]}"
    encrypted_bytes = encrypt_bytes(tar_bytes, key)

    enc_file = vault_dir / f"{backup_id}.enc"
    meta_file = vault_dir / f"{backup_id}.meta.json"

    enc_file.write_bytes(encrypted_bytes)

    record = {
        "backup_id": backup_id,
        "wallet": wallet,
        "snapshot_hash": bundle_hash,
        "encrypted_sha256": hashlib.sha256(encrypted_bytes).hexdigest(),
        "byte_size": len(encrypted_bytes),
        "raw_byte_size": len(tar_bytes),
        "created_at": manifest.get("created_at") or _now_iso(),
        "tx_hash": tx_hash or f"local-attestation-{backup_id}",
        "manifest": manifest,
    }
    meta_file.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    # Update index
    index_file = root / "state" / "vault" / "backup-index.json"
    index_data: list[dict[str, Any]] = []
    if index_file.is_file():
        try:
            loaded = json.loads(index_file.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                index_data = [item for item in loaded if item.get("backup_id") != backup_id]
        except Exception:
            pass
    index_data.append(record)
    index_file.write_text(json.dumps(index_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return record


def list_backups(root: Path, wallet: str | None = None) -> list[dict[str, Any]]:
    """List available backups from the vault index."""
    root = root.resolve()
    index_file = root / "state" / "vault" / "backup-index.json"
    if not index_file.is_file():
        # Fallback to scanning meta files in vault
        vault_dir = root / "state" / "vault" / "backups"
        if not vault_dir.is_dir():
            return []
        records = []
        for meta_p in vault_dir.glob("*.meta.json"):
            try:
                records.append(json.loads(meta_p.read_text(encoding="utf-8")))
            except Exception:
                pass
        records.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
        if wallet:
            records = [r for r in records if r.get("wallet") == wallet]
        return records

    try:
        data = json.loads(index_file.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        if wallet:
            data = [r for r in data if r.get("wallet") == wallet]
        return sorted(data, key=lambda r: str(r.get("created_at", "")), reverse=True)
    except Exception:
        return []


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
    """Execute lossless recovery into target_dir (or root):

    1. Decrypt ciphertext (fail-closed if key invalid or data corrupted).
    2. Extract to an isolated temporary directory.
    3. Audit Zip-Slip and verify all file hashes against snapshot_manifest.json.
    4. Non-destructively activate: if destination has existing data, move to pre_restore_archives.
    5. Re-bind local tool adapters so recovered memory is immediately usable.
    """
    root = root.resolve()
    destination = (target_dir or root).resolve()

    # Determine decryption key
    if key is None:
        if signature is None:
            raise ValueError("Either encryption key or wallet signature must be provided")
        sig_bytes = bytes.fromhex(signature) if isinstance(signature, str) else signature
        key = derive_key_from_signature(sig_bytes)

    # Determine encrypted payload
    if encrypted_bytes is None:
        if not backup_id:
            raise ValueError("Must provide either backup_id or encrypted_bytes")
        vault_file = root / "state" / "vault" / "backups" / f"{backup_id}.enc"
        if not vault_file.is_file():
            # Check destination vault too
            vault_file = destination / "state" / "vault" / "backups" / f"{backup_id}.enc"
        if not vault_file.is_file():
            raise ValueError(f"Backup file for {backup_id} was not found in vault")
        encrypted_bytes = vault_file.read_bytes()

    # 1. Decrypt (fails safely if key or ciphertext is invalid; original directory is untouched)
    plain_tar_bytes = decrypt_bytes(encrypted_bytes, key)
    actual_bundle_hash = hashlib.sha256(plain_tar_bytes).hexdigest()

    # 2. Extract into isolated temporary directory
    with tempfile.TemporaryDirectory() as temp_dir_str:
        temp_dir = Path(temp_dir_str)
        bio = io.BytesIO(plain_tar_bytes)

        with tarfile.open(fileobj=bio, mode="r:gz") as tar:
            members = tar.getmembers()
            # Zip-Slip and path traversal audit
            for member in members:
                norm_name = member.name.replace("\\", "/")
                if norm_name.startswith("/") or norm_name.startswith("\\"):
                    raise PermissionError(f"Absolute path member rejected: {member.name}")
                parts = Path(norm_name).parts
                if ".." in parts:
                    raise PermissionError(f"Zip-Slip path traversal rejected: {member.name}")
                if member.issym() or member.islnk():
                    link_target = member.linkname.replace("\\", "/")
                    if link_target.startswith("/") or ".." in Path(link_target).parts:
                        raise PermissionError(f"Symlink traversal rejected: {member.name} -> {member.linkname}")

            # Safe extraction
            if hasattr(tarfile, "data_filter"):
                tar.extractall(path=temp_dir, filter="data")
            else:
                tar.extractall(path=temp_dir)

        # 3. Verify manifest
        manifest_file = temp_dir / MANIFEST_FILENAME
        if not manifest_file.is_file():
            raise ValueError(f"Corrupt backup: missing {MANIFEST_FILENAME}")
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"Corrupt manifest: {exc}") from exc

        if not isinstance(manifest, dict) or manifest.get("product") not in (None, PRODUCT):
            raise ValueError("Snapshot manifest belongs to another product")
        file_hashes = manifest.get("file_hashes", {})
        # Reject unmanifested files in the extracted archive
        extracted_files = [str(p.relative_to(temp_dir)).replace("\\", "/") for p in temp_dir.rglob("*") if p.is_file()]
        for f in extracted_files:
            if f != MANIFEST_FILENAME and f not in file_hashes:
                raise ValueError(f"Manifest verification failed: unmanifested file '{f}' in archive")

        for rel_p, expected_hash in file_hashes.items():
            extracted_file = temp_dir / rel_p
            if not extracted_file.is_file():
                raise ValueError(f"Manifest verification failed: missing file {rel_p}")
            actual_file_hash = hashlib.sha256(extracted_file.read_bytes()).hexdigest()
            if actual_file_hash.lower() != expected_hash.lower():
                raise ValueError(f"Manifest verification failed: hash mismatch on {rel_p}")

        # 4. Non-destructive activation to destination directory
        destination.mkdir(parents=True, exist_ok=True)

        # Preserve existing state if destination is dirty (outside SAFE_DIRS to prevent recursion)
        has_existing = any((destination / d).exists() for d in SAFE_DIRS)
        if has_existing:
            archive_dir = destination / ".pre_restore_archives" / f"archive_{int(time.time())}"
            archive_dir.mkdir(parents=True, exist_ok=True)
            for d in SAFE_DIRS:
                src_existing = destination / d
                if src_existing.exists():
                    dst_archive = archive_dir / d
                    if src_existing.is_dir():
                        shutil.copytree(src_existing, dst_archive, dirs_exist_ok=True)
                    else:
                        shutil.copy2(src_existing, dst_archive)

        # Clear existing safe directory trees so restored state matches manifest exactly
        for d in SAFE_DIRS:
            target_d = destination / d
            if target_d.exists():
                if target_d.is_dir():
                    shutil.rmtree(target_d)
                else:
                    target_d.unlink()

        # Copy verified files from temp_dir to destination
        restored_count = 0
        for rel_p in file_hashes.keys():
            src_f = temp_dir / rel_p
            dst_f = destination / rel_p
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)
            restored_count += 1

        # Also copy manifest
        shutil.copy2(manifest_file, destination / MANIFEST_FILENAME)

    # 5. Re-bind local tool adapters to recovered directory
    from flowmory import local_tools
    rebound = local_tools.rebind_all(destination, home=home)

    return {
        "status": "success",
        "restored_to": str(destination),
        "files_restored": restored_count,
        "bundle_sha256": actual_bundle_hash,
        "manifest": manifest,
        "tools_rebound": rebound,
        "restored_at": _now_iso(),
    }
