"""Local JSON gateway for tool automation and encrypted backup/recovery entry points.

Serves both API endpoints and the compiled web UI static assets (web/dist):
- Entry 1: Tool discovery, manual registration, adapter binding, and workflow/memory status.
- Entry 2: Local sessions, encrypted full snapshot backup, and staged recovery.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766
MAX_BODY_BYTES = 16 * 1024
MAX_BACKUP_BYTES = 16 * 1024 * 1024
MAX_EXPANDED_BACKUP_BYTES = 128 * 1024 * 1024
MAX_BACKUP_FILES = 19999  # Offline recovery permits 20,000 entries including the manifest.
MAX_BACKUP_ENTRIES = MAX_BACKUP_FILES + 1
ALLOWED_UI_PORTS = {5173, 4173, DEFAULT_PORT}


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.status, self.code, self.detail = status, code, detail


def _find_web_dist(root: Path) -> Path | None:
    candidates = [
        root / "web" / "dist",
        Path(__file__).resolve().parent.parent / "web" / "dist",
    ]
    for c in candidates:
        if c.is_dir() and (c / "index.html").is_file():
            return c
    return None


_BACKUP_JOBS: dict[str, dict[str, Any]] = {}
_RESTORE_JOBS: dict[str, dict[str, Any]] = {}


def _snapshot_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"bk_[0-9a-f]{16}", value):
        raise ValueError("Invalid backup_id")
    return value


def _verify_staged_snapshot(staged_dir: Path) -> dict[str, Any]:
    from flowmory import backup

    manifest_file = staged_dir / backup.MANIFEST_FILENAME
    if not manifest_file.is_file() or manifest_file.is_symlink():
        raise ValueError("Snapshot manifest is missing or unsafe")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("product") not in (None, backup.PRODUCT):
        raise ValueError("Snapshot manifest belongs to another product")
    file_hashes = manifest.get("file_hashes")
    if not isinstance(file_hashes, dict):
        raise ValueError("Snapshot file hashes are missing")
    for rel_p, exp_hash in file_hashes.items():
        path = Path(rel_p)
        if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in backup.SAFE_DIRS:
            raise ValueError("Unsafe snapshot manifest path")
        f = staged_dir / path
        if f.is_symlink() or not f.is_file() or hashlib.sha256(f.read_bytes()).hexdigest() != exp_hash:
            raise ValueError(f"Hash verification failed for {rel_p}")
    for f in staged_dir.rglob("*"):
        if f.is_symlink():
            raise ValueError("Snapshot links are not supported")
        rel_p = f.relative_to(staged_dir).as_posix()
        if f.is_file() and rel_p != backup.MANIFEST_FILENAME and rel_p not in file_hashes:
            raise ValueError(f"Untrusted unmanifested file found in backup: {rel_p}")
    return manifest


def _find_marker_in_root(root: Path, marker: str) -> bool:
    """Verify that marker text actually appears in restored memory/event files or filenames."""
    if not marker or not marker.strip():
        return False
    needle = marker.strip()
    needle_lower = needle.lower()
    for search_dir in ["raw/events", "wiki", "projects"]:
        d = root / search_dir
        if not d.exists():
            continue
        for f in d.rglob("*"):
            if f.is_file() and not f.is_symlink():
                if needle_lower in f.name.lower() or needle in f.name:
                    return True
                try:
                    if needle in f.read_text(encoding="utf-8", errors="ignore"):
                        return True
                except Exception:
                    pass
    return False


_RESTORE_UNTRUSTED_PROOF_FIELDS = {
    "native_proof", "host_proof", "readback_proof", "proof", "receipt",
    "native_callback", "host_callback", "native_readback", "readback_report",
    "verified", "status",
}


def _restore_job_for(root: Path, restore_job_id: str) -> dict[str, Any] | None:
    from flowmory import restore_activation

    job = _RESTORE_JOBS.get(restore_job_id)
    if not isinstance(restore_job_id, str) or not re.fullmatch(r"rst_[0-9a-f]{16}", restore_job_id):
        return job
    durable_job = restore_activation.load_job(root, restore_job_id)
    if durable_job is not None:
        job = durable_job
    if not job:
        return None
    if job.get("_root") != str(root.resolve()):
        # Preserve the explicit cross-workspace denial for an in-process job ID.
        return job

    # A crash can leave the durable job state one write behind its activation journal.
    history = restore_activation.load_history(root, restore_job_id)
    if history["activation_receipt"] and job.get("status") in {"staged", "activating", "activation_uncertain"}:
        receipt = history["activation_receipt"]
        job.update({
            "status": "awaiting_host_readback",
            "stage": "awaiting_host_readback",
            "activated_at": receipt.get("activated_at"),
            "files_restored": receipt.get("files_restored"),
        })
        restore_activation.save_job(root, job)
    elif history["rollback_receipt"] and job.get("status") in {"staged", "activating", "activation_uncertain"}:
        job.update({"status": "failed", "stage": "rolled_back"})
        restore_activation.save_job(root, job)
    elif job.get("status") == "activating":
        # The activation journal is recovered before dispatch. With no receipt,
        # rollback or journal left, activation had not reached its first swap.
        job.update({"status": "staged", "stage": "awaiting_activation"})
        restore_activation.save_job(root, job)
    _RESTORE_JOBS[restore_job_id] = job
    return job


def _restore_job_owned_by(job: dict[str, Any], session: dict[str, Any], root: Path) -> bool:
    if job.get("_root") != str(root.resolve()):
        return False
    if job.get("_wallet") == session.get("wallet"):
        return True
    # Local sessions are short-lived process credentials; a new local session
    # on the same root must still be able to resume its local restore history.
    return job.get("_session_kind") == "local" and session.get("kind") == "local"


def _require_durable_restore_owner(
    root: Path, restore_job_id: str, session: dict[str, Any]
) -> dict[str, Any]:
    """Require a persisted restore job and its owner before project binding access."""
    from flowmory import restore_activation

    job = restore_activation.load_job(root, restore_job_id)
    if job is None:
        raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", "Restore job not found")
    if not _restore_job_owned_by(job, session, root):
        raise ApiError(HTTPStatus.FORBIDDEN, "E_RESTORE_OWNER", "Restore belongs to another workspace or session")
    return job


def _native_restore_readback(root: Path, job: dict[str, Any]) -> dict[str, Any]:
    """Match a post-activation host read callback to its approved project and release.

    This verifies Flowmory's recorded host callback and context delivery receipt;
    it does not prove that a model consumed or acted on the delivered context.
    """
    pending = {"verified": False, "evidence": None}
    restore_job_id = job.get("restore_job_id")
    if not restore_job_id:
        return pending

    from flowmory import capability_proof, memory_federation, project_id, restore_activation
    from flowmory.tool_registry import ToolRegistry

    history = restore_activation.load_history(root, restore_job_id)
    activation = history.get("activation_receipt")
    if not isinstance(activation, dict):
        return pending
    try:
        activated_at = datetime.fromisoformat(str(activation.get("activated_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return pending
    if activated_at.tzinfo is None:
        activated_at = activated_at.replace(tzinfo=timezone.utc)

    current_release = memory_federation.load_published_memory(root).get("release_id")
    if not isinstance(current_release, str) or not current_release:
        return pending
    approved = project_id.load_approved_project_map(root)
    receipt_root = root / "state" / "receipts" / "tools"
    try:
        if receipt_root.is_symlink() or not receipt_root.is_dir():
            return pending
        receipt_paths = tuple(receipt_root.glob("*.json"))
    except OSError:
        return pending

    event_index = capability_proof.build_event_location_index(root)
    for receipt_path in receipt_paths:
        try:
            if receipt_path.is_symlink() or receipt_path.resolve().parent != receipt_root.resolve():
                continue
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (not isinstance(receipt, dict) or receipt.get("restore_job_id") != restore_job_id
                    or receipt.get("status") != "configured" or receipt.get("verified") is not False):
                continue
            tool_id = str(receipt.get("tool_id") or "")
            source_project_id = str(receipt.get("source_project_id") or "")
            target_value = receipt.get("target_project_path")
            if not isinstance(target_value, str) or not target_value.strip():
                continue
            target_path = str(Path(target_value).expanduser().resolve())
            if (not tool_id or not source_project_id
                    or approved.get(target_path) != source_project_id):
                continue
            try:
                bound_at = datetime.fromisoformat(str(receipt.get("bound_at", "")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if bound_at.tzinfo is None:
                bound_at = bound_at.replace(tzinfo=timezone.utc)
            if bound_at <= activated_at:
                continue
            definition = ToolRegistry.load(root).resolve(tool_id)
            if definition is None:
                continue
            read_receipt, _write_receipt = capability_proof.latest_proof_receipts(
                root, tool=definition.tool_id, expected_project_id=source_project_id,
                event_index=event_index,
            )
            if read_receipt is None:
                continue
            proof = read_receipt.to_dict()
            if (proof.get("status") != "verified" or proof.get("direction") != "read"
                    or proof.get("project_id") != source_project_id
                    or proof.get("source") not in capability_proof.PROOF_RECEIPT_SOURCES):
                continue
            try:
                receipt_time = datetime.fromisoformat(str(proof.get("timestamp", "")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if receipt_time.tzinfo is None:
                receipt_time = receipt_time.replace(tzinfo=timezone.utc)
            if receipt_time <= bound_at:
                continue

            event_path = capability_proof._evidence_file(
                root, str(proof.get("evidence_path") or ""), event_index=event_index,
            )
            if event_path is None:
                continue
            event = json.loads(event_path.read_text(encoding="utf-8"))
            source = event.get("source") if isinstance(event, dict) else None
            host_proof = source.get("host_proof") if isinstance(source, dict) else None
            delivery = source.get("delivery") if isinstance(source, dict) else None
            session_id = event.get("session_id") if isinstance(event, dict) else None
            try:
                event_time = datetime.fromisoformat(str(event.get("timestamp", "")).replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                continue
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=timezone.utc)
            if (not isinstance(event, dict) or event.get("event_type") != "session_start"
                    or event.get("tool") != definition.tool_id
                    or event.get("project_id") != source_project_id
                    or str(Path(str(event.get("project_path") or "")).expanduser().resolve()) != target_path
                    or not isinstance(session_id, str) or not session_id.strip()
                    or not isinstance(host_proof, dict)
                    or host_proof.get("session_id") != session_id
                    or host_proof.get("integration") not in definition.proof_integrations
                    or source.get("kind") != proof.get("source")
                    or not isinstance(delivery, dict)
                    or delivery.get("project_id") != source_project_id
                    or delivery.get("release_id") != current_release
                    or not re.fullmatch(r"[0-9a-f]{64}", str(delivery.get("context_sha256") or ""))
                    or proof.get("operation_id") != f"read:{event.get('event_id')}"
                    or event_time <= bound_at):
                continue
            return {
                "verified": True,
                "evidence": {
                    "type": "native_hook_read_receipt",
                    "verification_mode": "host-reported",
                    "tool_id": definition.tool_id,
                    "session_id": session_id,
                    "host_integration": host_proof.get("integration"),
                    "host_event": host_proof.get("event"),
                    "project_id": source_project_id,
                    "approved_directory": target_path,
                    "release_id": current_release,
                    "event_id": event.get("event_id"),
                    "receipt_timestamp": proof.get("timestamp"),
                },
            }
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return pending


def _restore_job_response(root: Path, job: dict[str, Any], *, summary: bool = False) -> dict[str, Any]:
    from flowmory import restore_activation

    response = {
        key: value for key, value in job.items()
        if not key.startswith("_") and key != "readback_report"
    }
    if summary:
        summary_fields = {
            "restore_job_id", "job_id", "backup_id", "status", "stage",
            "files_verified", "files_count", "bundle_sha256", "created_at",
            "activated_at", "files_restored", "tools_rebound",
        }
        response = {key: value for key, value in response.items() if key in summary_fields}
    response["evidence"] = {
        "manual_report": job.get("readback_report"),
        "native_readback": {"verified": False, "evidence": None} if summary else _native_restore_readback(root, job),
        "history": restore_activation.load_history(root, job["restore_job_id"]),
    }
    return response


def handle_api(
    root: Path,
    method: str,
    path: str,
    params: dict[str, list[str]] | None = None,
    body: Any = None,
    auth_header: str = "",
) -> Any:
    return _dispatch(root, method, path, params or {}, body, auth_header)


def _dispatch(root, method, path, params, body, auth_header=""):
    from flowmory import key_store, restore_activation
    with restore_activation.guard(root):
        try:
            return _dispatch_unlocked(root, method, path, params, body, auth_header)
        except key_store.KeyStorageError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_KEY_STORAGE", str(exc)) from exc


def _dispatch_unlocked(
    root: Path,
    method: str,
    path: str,
    params: dict[str, list[str]],
    body: Any,
    auth_header: str = "",
) -> Any:
    from flowmory import backup, key_store, local_tools, restore_activation, webauth
    from flowmory.user_scope import ensure_user_scope

    try:
        ensure_user_scope(root)
    except ValueError as exc:
        raise ApiError(HTTPStatus.FORBIDDEN, "E_USER_SCOPE", str(exc)) from exc

    # Demo operations reuse the same gateway and fixed server data root.
    if path in {"/api/runtime/status", "/api/workflow/collect", "/api/workflow/candidates",
                "/api/unified/publish", "/api/workflow/context-preview"} or (
        path.startswith("/api/workflow/candidates/") and path.endswith("/review")
    ):
        from flowmory import demo_workflow

        if method == "GET" and path == "/api/runtime/status":
            return demo_workflow.runtime_status(root)
        if method == "GET" and path == "/api/workflow/candidates":
            return demo_workflow.candidates(root)
        if method == "POST" and path == "/api/workflow/collect":
            return demo_workflow.workflow_collect(root)
        if method == "POST" and path == "/api/unified/publish":
            return demo_workflow.publish(root)
        if method == "POST" and path == "/api/workflow/context-preview":
            if not isinstance(body, dict) or not isinstance(body.get("tool_id"), str):
                raise ValueError("tool_id must be a string")
            return demo_workflow.context_preview(root, body["tool_id"])
        if method == "POST" and path.startswith("/api/workflow/candidates/") and path.endswith("/review"):
            if not isinstance(body, dict) or body.get("decision") not in {"accept", "reject"}:
                raise ValueError("decision must be accept or reject")
            candidate_id = path[len("/api/workflow/candidates/"):-len("/review")]
            return demo_workflow.workflow_review(root, candidate_id, body["decision"])
        raise KeyError(path)

    demo_home = None
    demo_config = root / "state/demo-config.json"
    if demo_config.is_file():
        config = json.loads(demo_config.read_text(encoding="utf-8"))
        if config.get("demo") is True and config.get("home"):
            demo_home = Path(config["home"])
    if method == "GET" and path == "/api/restore/projects":
        session = webauth.handle_me(root, None, auth_header)
        restore_job_id = params.get("restore_job_id", [""])[0]
        _require_durable_restore_owner(root, restore_job_id, session)
        return local_tools.restore_project_sources(root, restore_job_id)
    if method == "GET" and path == "/api/restore/jobs":
        session = webauth.handle_me(root, None, auth_header)
        from flowmory import restore_activation

        jobs = restore_activation.load_jobs(root)
        visible = []
        for stored_job in jobs:
            job = _restore_job_for(root, stored_job["restore_job_id"])
            if job and _restore_job_owned_by(job, session, root):
                visible.append(_restore_job_response(root, job, summary=True))
        return {"jobs": visible}
    if method == "GET" and path.startswith("/api/restore/jobs/"):
        session = webauth.handle_me(root, None, auth_header)
        restore_job_id = path.removeprefix("/api/restore/jobs/")
        job = _restore_job_for(root, restore_job_id)
        if not job:
            raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", "Restore job not found")
        if not _restore_job_owned_by(job, session, root):
            raise ApiError(HTTPStatus.FORBIDDEN, "E_RESTORE_OWNER", "Restore belongs to another workspace or session")
        return _restore_job_response(root, job)
    if method == "POST" and path == "/api/tools/resolve":
        if not isinstance(body, dict) or not isinstance(body.get("input"), str):
            raise ValueError("input must be a string")
        return local_tools.resolve_tool_location(root, body["input"], tool_id=body.get("tool_id"))
    if method == "POST" and path == "/api/tools/plan":
        if not isinstance(body, dict) or not isinstance(body.get("tool_id"), str) or not isinstance(body.get("project_path"), str):
            raise ValueError("tool_id and project_path must be strings")
        if "restore_job_id" in body or "source_project_id" in body:
            session = webauth.handle_me(root, body, auth_header)
            if body.get("restore_job_id") and body.get("source_project_id"):
                _require_durable_restore_owner(root, body["restore_job_id"], session)
        return local_tools.plan_tool_binding(root, body["tool_id"], body.get("location_id", ""),
                                             project_path=Path(body["project_path"]), home=demo_home,
                                             restore_job_id=body.get("restore_job_id"),
                                             source_project_id=body.get("source_project_id"))
    if method == "POST" and path == "/api/tools/apply":
        if not isinstance(body, dict) or not isinstance(body.get("plan_hash"), str):
            raise ValueError("plan_hash must be a string")
        restore_job_id = local_tools.restore_binding_plan_job_id(root, body["plan_hash"])
        if restore_job_id:
            session = webauth.handle_me(root, body, auth_header)
            _require_durable_restore_owner(root, restore_job_id, session)
        return local_tools.apply_tool_binding(root, body["plan_hash"], home=demo_home)

    # Entry 1: Tool automation & workflow
    if method == "GET" and path == "/api/unified/status":
        from flowmory.unified_view import unified_status

        try:
            offset = int(params.get("offset", ["0"])[0])
        except (ValueError, IndexError) as exc:
            raise ValueError("Invalid memory offset") from exc
        if offset < 0:
            raise ValueError("Memory offset must be nonnegative")
        try:
            return unified_status(root, offset=offset)
        except ValueError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_UNIFIED_RELEASE", str(exc)) from exc
    if method == "GET" and path in {"/api/tools/discover", "/api/tools/probe"}:
        return local_tools.discover(root, home=demo_home)
    if method == "POST" and path == "/api/tools/register":
        if not isinstance(body, dict) or not isinstance(body.get("input"), str):
            raise ValueError("input must be a string")
        return local_tools.register(root, body["input"], home=demo_home)
    if method == "POST" and path == "/api/tools/bind":
        if not isinstance(body, dict) or not isinstance(body.get("tool_id"), str):
            raise ValueError("tool_id must be a string")
        target_path = Path(body["target_path"]).resolve() if body.get("target_path") else None
        return local_tools.bind_tool(root, body["tool_id"], target_path=target_path, home=demo_home)
    if method == "GET" and path == "/api/workflow/status":
        project_id = params.get("project_id", [None])[0]
        return local_tools.workflow_status(root, project_id=project_id)

    # Entry 2: Local or verified-wallet authentication
    if method == "POST" and path == "/api/auth/local":
        return webauth.handle_local(root, body)
    if method == "POST" and path == "/api/auth/wallet/nonce":
        return webauth.handle_wallet_nonce(root, body)
    if method == "POST" and path == "/api/auth/wallet/verify":
        return webauth.handle_wallet_verify(root, body)
    if method == "GET" and path == "/api/auth/me":
        return webauth.handle_me(root, body, auth_header)
    if method == "POST" and path == "/api/auth/logout":
        return webauth.handle_logout(root, body, auth_header)

    # Entry 2: Vault & Key Store
    if method == "GET" and path == "/api/vault/status":
        return key_store.get_vault_status(root)
    if method == "POST" and path == "/api/vault/setup":
        webauth.handle_me(root, body, auth_header)
        return key_store.create_vault(root)
    if method == "POST" and path == "/api/vault/verify-recovery":
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        return key_store.verify_recovery(root, fields.get("vault_id", ""), fields.get("recovery_code", ""))
    if method == "POST" and path == "/api/vault/unlock":
        fields = body if isinstance(body, dict) else {}
        with webauth.vault_unlock_guard(root, auth_header) as context:
            return key_store.unlock_vault(
                root,
                fields.get("vault_id", ""),
                fields.get("recovery_code"),
                **context,
            )
    if method == "POST" and path == "/api/vault/lock":
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        key_store.get_root_key(fields.get("key_handle", ""), session_wallet=session["wallet"])
        key_store.lock_vault(fields.get("key_handle", ""))
        return {"ok": True}

    # Entry 2: Backup Jobs & List
    if method == "GET" and path == "/api/backup/list":
        session = webauth.handle_me(root, body, auth_header)
        return backup.list_backups(root, wallet=None if session.get("kind") == "local" else session["wallet"])

    if method == "GET" and path == "/api/backup/download":
        session = webauth.handle_me(root, body, auth_header)
        backup_id = _snapshot_id((params.get("backup_id") or [None])[0])
        records = backup.list_backups(root, wallet=None if session.get("kind") == "local" else session["wallet"])
        if not any(record.get("backup_id") == backup_id for record in records):
            raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", "Snapshot not found for this session")
        vault_dir = root / "state" / "vault" / "backups"
        if vault_dir.resolve() != root.resolve() / "state" / "vault" / "backups":
            raise ValueError("Snapshot directory is unsafe")
        snapshot_file = vault_dir / f"{backup_id}.flowmory3"
        if snapshot_file.is_symlink() or not snapshot_file.is_file() or snapshot_file.resolve().parent != vault_dir:
            raise ValueError("Snapshot file is missing or unsafe")
        package = snapshot_file.read_bytes()
        if len(package) > MAX_BACKUP_BYTES or not package.startswith(b"LWM3"):
            raise ValueError("Snapshot is too large or not a Format 3 package")
        return {
            "format": backup.EXPORT_FORMAT,
            "backup_id": backup_id,
            "encrypted_payload_b64": base64.b64encode(package).decode("ascii"),
            "sha256": hashlib.sha256(package).hexdigest(),
            "byte_size": len(package),
        }

    if method == "GET" and path.startswith("/api/backup/jobs/"):
        session = webauth.handle_me(root, body, auth_header)
        job_id = path.split("/")[-1]
        job = _BACKUP_JOBS.get(job_id)
        if not job:
            raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", f"Job {job_id} not found")
        if job.get("_root") != str(root.resolve()) or job.get("_wallet") != session["wallet"]:
            raise ApiError(HTTPStatus.FORBIDDEN, "E_BACKUP_OWNER", "Backup belongs to another workspace or session")
        return {key: value for key, value in job.items() if not key.startswith("_")}

    if method == "POST" and path == "/api/backup/create":
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        wallet = session.get("wallet", "local_wallet")

        mode = fields.get("mode", "local")
        if session.get("kind") == "local" and mode != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local sessions only support local backups")
        vault_id = fields.get("vault_id")
        key_handle = fields.get("key_handle")
        if session.get("kind") == "local" and not key_handle:
            raise ValueError("Local backups require an unlocked vault key_handle")

        if not key_handle and "signature" not in fields and "packed_ciphertext_base64" not in fields:
            raise ValueError("Must provide either key_handle, wallet signature, or packed_ciphertext_base64")

        bundle = backup.create_backup_bundle(root)
        if bundle["manifest"]["total_files"] > MAX_BACKUP_FILES:
            raise ValueError("Snapshot exceeds the 19,999 file count limit")
        snapshot_id = f"bk_{bundle['sha256'][:16]}"
        tar_bytes = bundle["tar_bytes"]
        _bounded_snapshot_tar(tar_bytes)

        job_id = f"job_{secrets.token_hex(8)}"
        _BACKUP_JOBS[job_id] = {
            "_root": str(root.resolve()),
            "_wallet": wallet,
            "job_id": job_id,
            "mode": mode,
            "stage": "queued",
            "status": "in_progress",
            "created_at": backup._now_iso(),
            "bytes_done": 0,
            "total_bytes": len(tar_bytes),
        }

        # Resolve encryption key R
        _BACKUP_JOBS[job_id]["stage"] = "key_ready"
        R = None
        if key_handle:
            R = key_store.get_root_key(key_handle, session_wallet=wallet)
        elif "signature" in fields:
            sig_hex = str(fields["signature"]).strip()
            sig_bytes = bytes.fromhex(sig_hex)
            R = backup.derive_key_from_signature(sig_bytes)

        _BACKUP_JOBS[job_id]["stage"] = "snapshot_frozen"
        _BACKUP_JOBS[job_id]["stage"] = "encrypted"

        vault_dir = root / "state" / "vault" / "backups"
        vault_dir.mkdir(parents=True, exist_ok=True)

        if R:
            v_id = vault_id or "vlt_default"
            pkg_bytes, header = backup.encrypt_format3(
                tar_bytes, R, vault_id=v_id, snapshot_id=snapshot_id
            )
        elif "packed_ciphertext_base64" in fields:
            pkg_bytes = base64.b64decode(fields["packed_ciphertext_base64"])
        else:
            default_k = secrets.token_bytes(32)
            pkg_bytes = backup.encrypt_bytes(tar_bytes, default_k)

        if len(pkg_bytes) > MAX_BACKUP_BYTES:
            _BACKUP_JOBS[job_id].update({"stage": "failed", "status": "failed"})
            raise ValueError("Snapshot exceeds the 16 MB encrypted package limit")
        if R:
            (vault_dir / f"{snapshot_id}.flowmory3").write_bytes(pkg_bytes)
        (vault_dir / f"{snapshot_id}.enc").write_bytes(pkg_bytes)

        if mode == "remote":
            remote_broker = root / "state" / "remote-backup-config.json"
            if not remote_broker.is_file():
                _BACKUP_JOBS[job_id]["stage"] = "failed"
                _BACKUP_JOBS[job_id]["status"] = "failed"
                _BACKUP_JOBS[job_id]["error"] = "Remote backup destination is not configured"
                raise ApiError(
                    HTTPStatus.BAD_GATEWAY,
                    "E_REMOTE_BACKUP_NOT_CONFIGURED",
                    "Remote backup destination is not configured",
                )

        _BACKUP_JOBS[job_id]["stage"] = "local_saved"
        real_tx = fields.get("tx_hash") or None
        record = {
            "backup_id": snapshot_id,
            "wallet": wallet,
            "snapshot_hash": bundle["sha256"],
            "byte_size": len(pkg_bytes),
            "created_at": bundle["created_at"],
            "tx_hash": real_tx,
            "manifest": bundle["manifest"],
        }
        (vault_dir / f"{snapshot_id}.meta.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        index_file = root / "state" / "vault" / "backup-index.json"
        index_data: list[dict[str, Any]] = []
        if index_file.is_file():
            try:
                loaded = json.loads(index_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    index_data = [item for item in loaded if item.get("backup_id") != snapshot_id]
            except Exception:
                pass
        index_data.append(record)
        index_file.write_text(json.dumps(index_data, ensure_ascii=False, indent=2), encoding="utf-8")

        _BACKUP_JOBS[job_id].update({
            "stage": "complete",
            "status": "succeeded",
            "backup_id": snapshot_id,
            "snapshot_hash": bundle["sha256"],
            "byte_size": len(pkg_bytes),
            "manifest": bundle["manifest"],
        })
        record["job_id"] = job_id
        record["status"] = "complete"
        return record

    # Two-Phase Restore
    if method == "POST" and path == "/api/memory/recall":
        webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        question = fields.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise ValueError("question must contain 1 to 2,000 characters")
        project_path = fields.get("project_path")
        if project_path is not None and (not isinstance(project_path, str) or len(project_path) > 4096):
            raise ValueError("project_path must be a string of at most 4,096 characters")
        limit = fields.get("limit", 6)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("limit must be an integer between 1 and 20")
        mode = fields.get("mode", "compact")
        if mode not in {"compact", "deep"}:
            raise ValueError("mode must be compact or deep")
        from flowmory import memory_api

        return memory_api.recall(
            root,
            question.strip(),
            project_path=project_path.strip() if project_path and project_path.strip() else None,
            limit=limit,
            mode=mode,
        )

    if method == "POST" and path == "/api/restore/prepare":
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        if fields.get("format") not in (None, backup.EXPORT_FORMAT):
            raise ValueError("Snapshot format belongs to another product")
        backup_id = _snapshot_id(fields.get("backup_id"))

        R = None
        if fields.get("key_handle"):
            R = key_store.get_root_key(fields["key_handle"], session_wallet=session.get("wallet"))
        elif fields.get("recovery_code"):
            R = key_store.decode_recovery_code(fields["recovery_code"])
        elif fields.get("signature"):
            sig_bytes = bytes.fromhex(str(fields["signature"]).strip())
            R = backup.derive_key_from_signature(sig_bytes)

        if not R:
            raise ValueError("Root key R is required (provide key_handle, recovery_code, or signature)")

        pkg_bytes = None
        if fields.get("encrypted_payload_b64"):
            encoded_payload = fields["encrypted_payload_b64"]
            max_encoded_bytes = ((MAX_BACKUP_BYTES + 2) // 3) * 4
            if not isinstance(encoded_payload, str) or len(encoded_payload) > max_encoded_bytes:
                raise ValueError("Snapshot exceeds the 16 MB encrypted package limit")
            pkg_bytes = base64.b64decode(encoded_payload, validate=True)
        else:
            if not any(record.get("backup_id") == backup_id for record in backup.list_backups(
                root, wallet=None if session.get("kind") == "local" else session["wallet"],
            )):
                raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", "Snapshot not found for this session")
            vault_file = root / "state" / "vault" / "backups" / f"{backup_id}.flowmory3"
            if not vault_file.is_file() or vault_file.is_symlink():
                vault_file = root / "state" / "vault" / "backups" / f"{backup_id}.enc"
            if not vault_file.is_file():
                raise ValueError(f"Backup file for {backup_id} not found in vault")
            pkg_bytes = vault_file.read_bytes()

        if len(pkg_bytes) > MAX_BACKUP_BYTES:
            raise ValueError("Snapshot exceeds the 16 MB encrypted package limit")

        if pkg_bytes.startswith(b"LWM3"):
            plain_tar_bytes, _header = backup.decrypt_format3(pkg_bytes, R)
            if _header.get("snapshot_id") != backup_id:
                raise ValueError("Snapshot identity does not match backup_id")
        else:
            plain_tar_bytes = backup.decrypt_bytes(pkg_bytes, R)

        expanded_tar = _bounded_snapshot_tar(plain_tar_bytes)
        restore_job_id = f"rst_{secrets.token_hex(8)}"
        staged_dir = root / ".restore-staging" / restore_job_id
        if staged_dir.resolve() != root.resolve() / ".restore-staging" / restore_job_id:
            raise ValueError("Restore staging directory is unsafe")
        staged_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged_dir.parent.chmod(0o700)

        import tarfile

        bio = io.BytesIO(expanded_tar)
        with tarfile.open(fileobj=bio, mode="r:") as tar:
            members = tar.getmembers()
            if len(members) > MAX_BACKUP_ENTRIES:
                raise ValueError("Snapshot exceeds the 20,000 archive entry limit (including the manifest)")
            for member in members:
                norm = member.name.replace("\\", "/")
                if norm.startswith("/") or ".." in Path(norm).parts:
                    raise PermissionError(f"Zip-Slip path traversal rejected: {member.name}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError("Snapshot links and special files are not supported")
            if hasattr(tarfile, "data_filter"):
                tar.extractall(path=staged_dir, filter="data")
            else:
                tar.extractall(path=staged_dir)

        manifest = _verify_staged_snapshot(staged_dir)
        file_hashes = manifest["file_hashes"]
        _RESTORE_JOBS[restore_job_id] = {
            "_root": str(root.resolve()),
            "_wallet": session["wallet"],
            "_session_kind": session["kind"],
            "restore_job_id": restore_job_id,
            "job_id": restore_job_id,
            "backup_id": backup_id,
            "staged_dir": str(staged_dir),
            "files_verified": len(file_hashes),
            "files_count": len(file_hashes),
            "bundle_sha256": manifest.get("bundle_sha256", ""),
            "manifest": manifest,
            "status": "staged",
            "stage": "awaiting_activation",
            "created_at": backup._now_iso(),
        }
        restore_activation.save_job(root, _RESTORE_JOBS[restore_job_id])
        return {key: value for key, value in _RESTORE_JOBS[restore_job_id].items() if not key.startswith("_")}

    if method == "POST" and path == "/api/restore/activate":
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        restore_job_id = fields.get("restore_job_id") or fields.get("job_id")
        if not restore_job_id:
            raise ValueError("Invalid or missing restore_job_id")
        job = _restore_job_for(root, restore_job_id)
        if not job:
            raise ValueError("Invalid or missing restore_job_id")
        if not _restore_job_owned_by(job, session, root):
            raise ApiError(HTTPStatus.FORBIDDEN, "E_RESTORE_OWNER", "Restore belongs to another workspace or wallet")
        if fields.get("approved") is not True:
            raise ValueError("Explicit activation approval is required")
        if job["status"] != "staged":
            raise ValueError(f"Job is not staged (current status: {job['status']})")

        staged_dir = Path(job["staged_dir"])
        if staged_dir.resolve() != root.resolve() / ".restore-staging" / restore_job_id:
            raise ValueError("Restore staging directory is unsafe")
        if _verify_staged_snapshot(staged_dir) != job["manifest"]:
            raise ValueError("Prepared snapshot manifest changed; prepare restore again")
        job["status"] = "activating"
        job["stage"] = "activating"
        restore_activation.save_job(root, job)
        try:
            activation = restore_activation.activate(root, staged_dir, job_id=restore_job_id,
                                                      backup_id=job["backup_id"], manifest=job["manifest"])
        except restore_activation.RestoreCommitUncertainError as exc:
            job["status"] = "activation_uncertain"
            job["stage"] = "activation_uncertain"
            try:
                restore_activation.save_job(root, job)
            except OSError:
                # The activation journal and receipt are authoritative when the
                # same filesystem failure also prevents this status update.
                pass
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_RESTORE_COMMIT_UNCERTAIN", str(exc)) from exc
        except restore_activation.RestoreActivationError as exc:
            job["status"] = "failed"
            job["stage"] = "failed"
            restore_activation.save_job(root, job)
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_RESTORE_INTERRUPTED", str(exc)) from exc
        except OSError as exc:
            job["status"] = "failed"
            job["stage"] = "failed"
            restore_activation.save_job(root, job)
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_RESTORE_INTERRUPTED",
                           "Activation preparation failed; active data was not changed. Prepare again.") from exc
        # Stored source-machine receipts do not authorize writes to host projects.
        # Reconfiguration on this machine uses the ordinary preview/approval path.
        rebound_tools = []
        job["status"] = "awaiting_host_readback"
        job["stage"] = "awaiting_host_readback"
        job["activated_at"] = activation.get("activated_at")
        job["files_restored"] = activation["files_restored"]
        job["tools_rebound"] = rebound_tools
        restore_activation.save_job(root, job)
        return {
            "restore_job_id": restore_job_id,
            "job_id": restore_job_id,
            "status": "awaiting_host_readback",
            "files_restored": activation["files_restored"],
            "tools_rebound": rebound_tools,
        }

    if method == "POST" and path == "/api/restore/verify-readback":
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        restore_job_id = fields.get("restore_job_id") or fields.get("job_id")
        if not restore_job_id:
            raise ValueError("Invalid or missing restore_job_id")
        job = _restore_job_for(root, restore_job_id)
        if not job:
            raise ValueError("Invalid or missing restore_job_id")
        if not _restore_job_owned_by(job, session, root):
            raise ApiError(HTTPStatus.FORBIDDEN, "E_RESTORE_OWNER", "Restore belongs to another workspace or session")
        if job.get("status") != "awaiting_host_readback":
            raise ValueError(f"Job is not awaiting host readback (current status: {job.get('status')})")
        if _native_restore_readback(root, job).get("verified") is True:
            raise ValueError("Native host readback is already verified; no manual report is needed")

        if any(key in fields for key in _RESTORE_UNTRUSTED_PROOF_FIELDS):
            raise ValueError("Native host proof cannot be supplied through the manual readback report endpoint")

        tool_id = fields.get("tool_id")
        marker = fields.get("marker")
        session_id = fields.get("session_id")

        if not isinstance(tool_id, str) or not tool_id.strip():
            raise ValueError("tool_id is required for host readback verification")
        if not isinstance(marker, str) or not marker.strip():
            raise ValueError("marker is required for host readback verification")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id is required for host readback verification")
        tool_id, marker, session_id = tool_id.strip(), marker.strip(), session_id.strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", tool_id):
            raise ValueError("tool_id has invalid characters")

        # Verify marker presence in restored memories
        if not _find_marker_in_root(root, marker):
            raise ValueError(f"Readback marker '{marker}' does not exist in restored data")

        # Verify tool binding receipt exists in restored root
        receipt_dir = root / "state" / "receipts" / "tools"
        receipt_file = receipt_dir / f"{tool_id}.json"
        if (receipt_dir.is_symlink() or receipt_file.is_symlink()
                or receipt_file.resolve().parent != receipt_dir.resolve() or not receipt_file.is_file()):
            raise ValueError(f"Tool {tool_id} does not have an active binding receipt in restored data")

        # Caller-supplied session text and local files cannot prove native context use.
        # Retain the report while independent host readback remains pending.
        job["readback_report"] = {
            "tool_id": tool_id,
            "session_id": session_id,
            "marker": marker,
            "reported_at": backup._now_iso(),
        }
        restore_activation.save_job(root, job)
        return {
            "status": "awaiting_host_readback",
            "verified": False,
            "evidence_type": "manual_report",
            "tool_id": tool_id,
            "marker": marker,
            "session_id": session_id,
        }

    if method == "POST" and path == "/api/backup/restore":
        session = webauth.handle_me(root, body, auth_header)
        if session.get("kind") == "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Use staged restore with explicit activation")
        raise ApiError(
            HTTPStatus.FORBIDDEN,
            "E_STAGED_RESTORE_REQUIRED",
            "Use staged restore with explicit activation",
        )

    raise KeyError(path)


def _bounded_snapshot_tar(compressed: bytes) -> bytes:
    """Bound gzip expansion before tar parsing or filesystem extraction."""
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        expanded = stream.read(MAX_EXPANDED_BACKUP_BYTES + 1)
    if len(expanded) > MAX_EXPANDED_BACKUP_BYTES:
        raise ValueError("Snapshot exceeds the 128 MB expanded snapshot limit")
    return expanded


def make_handler(root: Path) -> type[BaseHTTPRequestHandler]:
    web_dist = _find_web_dist(root)

    class GatewayHandler(BaseHTTPRequestHandler):
        server_version = "flowmory/gateway"
        protocol_version = "HTTP/1.1"

        def _send_json(self, status: HTTPStatus, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def _check_origin(self) -> None:
            host_header = self.headers.get("Host", "")
            host = urlparse("http://" + host_header)
            if host.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ApiError(HTTPStatus.FORBIDDEN, "E_HOST", "Loopback Host required")
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                raise ApiError(HTTPStatus.FORBIDDEN, "E_ORIGIN", "Cross-site requests are not allowed")
            origin = self.headers.get("Origin")
            allowed_ports = set(ALLOWED_UI_PORTS)
            if hasattr(self.server, "server_port"):
                allowed_ports.add(self.server.server_port)
            if host.port:
                allowed_ports.add(host.port)
            if origin:
                parsed = urlparse(origin)
                if (
                    parsed.scheme != "http"
                    or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
                    or parsed.port not in allowed_ports
                    or parsed.path not in {"", "/"}
                    or parsed.username
                    or parsed.password
                ):
                    raise ApiError(HTTPStatus.FORBIDDEN, "E_ORIGIN", "Untrusted browser origin")

        def _read_body(self) -> Any:
            if self.headers.get("Transfer-Encoding"):
                raise ApiError(HTTPStatus.BAD_REQUEST, "E_BODY", "Chunked requests are not supported")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if urlparse(self.path).path == "/api/restore/prepare":
                # A 16 MB encrypted package expands to roughly 21.4 MB in base64.
                max_limit = MAX_BACKUP_BYTES * 3 // 2
            else:
                max_limit = MAX_BACKUP_BYTES if self.path.startswith("/api/backup/") else MAX_BODY_BYTES
            if length < 0 or length > max_limit:
                raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "E_BODY_LIMIT", "Request body too large")
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "E_CONTENT_TYPE", "JSON body required")
            if not length:
                return None
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def _serve_static(self, dist_path: Path | None, req_path: str) -> None:
            if not dist_path or not dist_path.is_dir():
                fallback = (
                    b"<!doctype html><html><head><meta charset='utf-8'>"
                    b"<title>Flowmory</title></head><body>"
                    b"<h1>Flowmory Gateway</h1>"
                    b"<p>Local API is active. Web UI not built yet.</p>"
                    b"<p>Run <code>npm --prefix web run build</code> to compile the frontend.</p>"
                    b"</body></html>"
                )
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(fallback)))
                self.end_headers()
                self.wfile.write(fallback)
                return

            clean_path = req_path.strip("/")
            if not clean_path:
                clean_path = "index.html"
            target = (dist_path / clean_path).resolve()
            try:
                target.relative_to(dist_path.resolve())
            except ValueError:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": {"code": "E_PATH", "message": "Access denied"}},
                )
                return

            if not target.is_file():
                # SPA routing fallback for non-asset paths
                if "." not in Path(clean_path).name:
                    target = dist_path / "index.html"
                else:
                    self.send_response(HTTPStatus.NOT_FOUND)
                    self.end_headers()
                    return

            mime_type, _ = mimetypes.guess_type(str(target))
            content_type = mime_type or "application/octet-stream"
            if content_type.startswith("text/") or content_type in {
                "application/javascript",
                "application/json",
            }:
                content_type += "; charset=utf-8"

            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _serve(self, method: str) -> None:
            try:
                self._check_origin()
                if urlparse(self.path).path == "/api/auth/local" and not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    raise ApiError(HTTPStatus.FORBIDDEN, "E_PEER", "Loopback client required")
                body = self._read_body() if method == "POST" else None
                parsed = urlparse(self.path)
                data = _dispatch(
                    root,
                    method,
                    parsed.path,
                    parse_qs(parsed.query),
                    body,
                    self.headers.get("Authorization", ""),
                )
            except KeyError:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": {"code": "E_NOT_FOUND", "message": "Route is not active"}},
                )
                return
            except ApiError as exc:
                self.close_connection = True
                self._send_json(exc.status, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})
                return
            except (ValueError, UnicodeError) as exc:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": {"code": "E_SCHEMA", "message": str(exc)}},
                )
                return
            except Exception:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {
                        "ok": False,
                        "error": {
                            "code": "E_INTERNAL",
                            "message": "Local service could not complete the request",
                        },
                    },
                )
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/"):
                self._serve("GET")
            else:
                try:
                    self._check_origin()
                    self._serve_static(web_dist, parsed.path)
                except ApiError as exc:
                    self._send_json(exc.status, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})

        def do_POST(self) -> None:
            self._serve("POST")

        def do_OPTIONS(self) -> None:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": {"code": "E_ORIGIN", "message": "Use the same-origin local proxy"}},
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    return GatewayHandler


def serve_gateway(
    root: Path | None = None,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> None:
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("The local gateway must bind to loopback")
    if root is None:
        env_root = (
            os.environ.get("FLOWMORY_DATA_DIR")
            or os.environ.get("FLOWMORY_ROOT")
            or os.environ.get("FLOWMORY_RUNTIME_ROOT")
        )
        resolved_root = Path(env_root).resolve() if env_root else Path.cwd().resolve()
    else:
        resolved_root = root.resolve()

    server = ThreadingHTTPServer((host, port), make_handler(resolved_root))
    print(f"Serving Flowmory at http://{host}:{port}/ (root={resolved_root})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
