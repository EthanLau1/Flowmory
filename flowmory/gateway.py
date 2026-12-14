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
import shutil
import tarfile
import tempfile
import threading
import time
from tomllib import TOMLDecodeError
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
_WEB3_AUTHORIZE_UPLOAD_PATH = "/api/web3-backup/authorize-upload"
_DECISION_PATHS = {"/api/v1/decisions/" + op for op in ("list", "correct", "import", "export", "publish")}
_WEB3_POST_PATHS = {"/api/web3-backup/full-preview", "/api/web3-backup/selection-preview", "/api/web3-backup/package", "/api/web3-backup/prepare-restore", _WEB3_AUTHORIZE_UPLOAD_PATH}
_WEB3_CONFIG_PATH = "/api/web3-backup/config"
OWNER_ACCESS_HEADER = "X-Flowmory-Local-Access"
CONNECTION_IDLE_SECONDS = 15
REQUEST_BODY_SECONDS = 45
MAX_GATEWAY_CONNECTIONS = 64
_OWNER_LOGIN_PATHS = {"/api/auth/local", "/api/auth/wallet/nonce", "/api/auth/wallet/verify"}


class _LocalHTTPServer(ThreadingHTTPServer):
    """Keep local socket time and request worker usage bounded."""

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(MAX_GATEWAY_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(CONNECTION_IDLE_SECONDS)
        return request, address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.status, self.code, self.detail = status, code, detail


def _is_authenticated(root: Path, auth_header: str) -> bool:
    if not auth_header or not auth_header.startswith("Bearer "):
        return False
    try:
        from flowmory import webauth
        webauth.handle_me(root, None, auth_header)
        return True
    except Exception:
        return False


def _find_web_dist(root: Path) -> Path | None:
    candidates = [
        root / "web" / "dist",
        Path(__file__).resolve().parent.parent / "web" / "dist",
        Path(__file__).resolve().parent / "resources" / "web",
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

    from flowmory import capability_proof, local_tools, memory_federation, project_id, restore_activation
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
            receipt = local_tools.validated_restored_binding(root, tool_id, restore_job_id)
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
            "quarantined_derived_views", "rebuilt_release_id", "derived_views_rebuilt",
        }
        response = {key: value for key, value in response.items() if key in summary_fields}
    from flowmory.native_restore_trace import restore_trace_evidence

    trace = {"verified": False, "evidence": None, "history": []} if summary else restore_trace_evidence(root, job["restore_job_id"])
    response["verified"] = trace["verified"]
    response["evidence"] = {
        "manual_report": job.get("readback_report"),
        "native_readback": {"verified": False, "evidence": None} if summary else _native_restore_readback(root, job),
        "explicit_native_trace": trace,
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
    if method == "POST" and path == "/api/tools/bind":
        raise ApiError(HTTPStatus.GONE, "E_HOST_WRITE_RETIRED", "Native host writes are retired")
    from flowmory import key_store, restore_activation
    from flowmory.harvest import canonical_data_root
    from flowmory.runtime_lock import RuntimeBusyError, guard as runtime_guard

    root = canonical_data_root(Path(root))
    from flowmory.collection import validate_runtime_root
    validate_runtime_root(root)
    try:
        from flowmory import local_tools, webauth

        if method == "POST" and path == "/api/auth/logout":
            # Session revocation must work without running restore recovery.
            if not auth_header.startswith("Bearer ") or auth_header[7:].strip().startswith("local_"):
                return _dispatch_unlocked(root, method, path, params, body, auth_header)
            if not root.is_dir():
                raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Session required")
            with runtime_guard(root, recover_pending=False):
                return _dispatch_unlocked(root, method, path, params, body, auth_header)

        if method == "GET" and path == _WEB3_CONFIG_PATH:
            _require_local_web3_session(root, auth_header)

        read_only = method == "GET" and (
            path in {
                "/api/runtime/status", "/api/vault/status", "/api/auth/me",
                "/api/tools/discover", "/api/tools/probe",
                "/api/workflow/status", "/api/workflow/candidates",
                "/api/collection/status", "/api/collection/read", "/api/collection/source",
                "/api/unified/status", "/api/unified/read", "/api/unified/projects",
                "/api/source/view", "/api/refresh/daily",
                "/api/releases/list", "/api/releases/diff", "/api/releases/archive",
                "/api/releases/change-ledger", "/api/project-sync/status",
                "/api/auto-backup/status", "/api/restore/relocate/status",
                "/api/backup/list", "/api/backup/download", "/api/restore/projects",
                _WEB3_CONFIG_PATH,
            }
            or path.startswith("/api/backup/jobs/")
        )
        if method == "POST" and path == "/api/memory/recall" and (
                not isinstance(body, dict) or body.get("native_trace") is None):
            # Ordinary search must not reconcile a pending restore or acquire
            # the publication writer before reading.
            read_only = True
        if (method == "POST" and path == "/api/backup/create"
                and isinstance(body, dict) and (
                    body.get("mode", "local") != "local" or "packed_ciphertext_base64" in body
                )):
            # Refused backup requests cannot create a runtime or recover a pending write.
            if not root.is_dir():
                raise ApiError(HTTPStatus.UNAUTHORIZED, "E_NO_SESSION", "Session required")
            read_only = True
        if method == "POST" and path == _WEB3_AUTHORIZE_UPLOAD_PATH:
            _require_local_web3_session(root, auth_header)
            _enabled_web3_config()
            read_only = True
        if method == "POST" and path in {"/api/tools/resolve", "/api/tools/register"}:
            if webauth.handle_me(root, None, auth_header)["kind"] != "local":
                raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access is required")
            read_only = path == "/api/tools/resolve"
        if not read_only:
            public_post = {
                "/api/auth/local", "/api/auth/wallet/nonce", "/api/auth/wallet/verify",
            }
            demo_post = {
                "/api/workflow/collect", "/api/unified/publish", "/api/workflow/context-preview",
            }
            protected_post = {
                "/api/tools/register",
                "/api/workspaces/authorize", "/api/workspaces/revoke", "/api/tools/plan", "/api/tools/apply", "/api/backup/index-repair",
                "/api/releases/rollback/preview", "/api/releases/rollback/apply", "/api/releases/unlock",
                "/api/project-sync/preview", "/api/project-sync/confirm",
                "/api/project-sync/remove/preview", "/api/project-sync/remove/confirm",
                "/api/auto-backup/policy", "/api/auto-backup/run",
                "/api/restore/relocate/preview", "/api/restore/relocate/confirm",
                "/api/vault/setup", "/api/vault/verify-recovery", "/api/vault/unlock", "/api/vault/lock",
                "/api/backup/create", "/api/backup/restore", "/api/memory/recall",
                "/api/restore/prepare", "/api/restore/activate", "/api/restore/verify-readback",
            } | _WEB3_POST_PATHS | _DECISION_PATHS
            if method == "POST":
                is_review = path.startswith("/api/workflow/candidates/") and path.endswith("/review")
                demo_route = path in demo_post or is_review
                if not (demo_route or path in public_post or path in protected_post):
                    raise KeyError(path)
                publicly_allowed = path in public_post or (
                    demo_route and local_tools._demo_config(root).get("demo") is True
                )
            elif method == "GET" and (path == "/api/restore/jobs" or path.startswith("/api/restore/jobs/")):
                # Fetching restore history can reconcile a saved job with its activation receipt.
                publicly_allowed = False
            else:
                raise KeyError(path)
            if path in _WEB3_POST_PATHS:
                _require_local_web3_session(root, auth_header)
                _enabled_web3_config()
            elif not publicly_allowed:
                webauth.handle_me(root, None, auth_header)
        boundary = runtime_guard(root, read_only=True) if read_only else restore_activation.guard(root)
        with boundary:
            return _dispatch_unlocked(root, method, path, params, body, auth_header)
    except RuntimeBusyError as exc:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_RUNTIME_BUSY", str(exc)) from exc
    except key_store.KeyStorageError as exc:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_KEY_STORAGE", str(exc)) from exc
    except TOMLDecodeError as exc:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_PRIVACY_RULES",
                       "Privacy rules are invalid; repair privacy_rules.toml and retry") from exc


def _dispatch_unlocked(
    root: Path,
    method: str,
    path: str,
    params: dict[str, list[str]],
    body: Any,
    auth_header: str = "",
) -> Any:
    if method == "POST" and path == "/api/tools/bind":
        raise ApiError(HTTPStatus.GONE, "E_HOST_WRITE_RETIRED", "Native host writes are retired")
    from flowmory import backup, key_store, local_tools, restore_activation, webauth
    from flowmory.user_scope import ensure_user_scope

    try:
        ensure_user_scope(root)
    except ValueError as exc:
        raise ApiError(HTTPStatus.FORBIDDEN, "E_USER_SCOPE", str(exc)) from exc

    if method == "POST" and path == "/api/auth/logout":
        return webauth.handle_logout(root, body, auth_header)

    if method == "GET" and path == _WEB3_CONFIG_PATH:
        from flowmory import web3_backup

        _require_local_web3_session(root, auth_header)
        return web3_backup.config()
    if method == "POST" and path in _DECISION_PATHS:
        from flowmory import decision_store
        session = webauth.handle_me(root, None, auth_header)
        if session["kind"] != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access required")
        if not isinstance(body, dict) or not isinstance(body.get("request", {}), dict):
            raise ValueError("Invalid decision request")
        op = path.rsplit("/", 1)[1]
        pid = body.get("project_id")
        request = body.get("request", {})
        try:
            if op == "publish":
                decision_store.require_project(root, pid)
                from flowmory.memory_federation import compile_federated_memory
                return compile_federated_memory(root)
            if op == "export":
                from flowmory.project_export import export
                return export(root, pid, request.get("keys"))
            return decision_store.transact(root, pid, op, request, auth_header, body.get("confirmation"))
        except PermissionError as exc:
            raise ApiError(HTTPStatus.FORBIDDEN, "E_PROJECT", "Project unavailable") from exc
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            if str(exc) in {"decision_preview_expired", "source_coverage_incomplete", "publication_pending",
                            "decision_history_unavailable", "decision_source_unavailable"}:
                raise ApiError(HTTPStatus.CONFLICT, "E_STALE", "Check source coverage and refresh the preview") from exc
            raise ApiError(HTTPStatus.BAD_REQUEST, "E_DECISION", "Invalid decision request") from exc

    if method == "POST" and path in _WEB3_POST_PATHS:
        from flowmory import web3_backup

        session = _require_local_web3_session(root, auth_header)
        config = _enabled_web3_config()
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object")
        if path == "/api/web3-backup/full-preview":
            webauth._public_key(body.get("wallet"))
            bundle = _checked_snapshot_bundle(root)
            return {"byte_size": len(bundle["tar_bytes"]), "files": len(bundle["manifest"]["file_hashes"])}
        if path == "/api/web3-backup/selection-preview":
            return web3_backup.selection_preview(root, body.get("selection"), body.get("wallet"),
                                                   config["program_id"])[1]
        if path == "/api/web3-backup/package":
            if "selection" in body:
                return web3_backup.prepare_draft(
                    root, lambda: web3_backup.selection_bytes(root, body, config["program_id"]),
                    body, config["program_id"])

            return web3_backup.prepare_draft(
                root, lambda: _checked_snapshot_bundle(root)["tar_bytes"], body, config["program_id"]
            )
        if path == _WEB3_AUTHORIZE_UPLOAD_PATH:
            return web3_backup.require_draft_authority(root, body, config["program_id"])
        tar_bytes = web3_backup.decrypt_snapshot(body, config["program_id"])
        from flowmory.project_export import SELECTION, review
        from flowmory.decision_state import decode
        if tar_bytes.startswith(SELECTION):
            package = decode(tar_bytes[len(SELECTION):])
            review(package)
            return {"status": "selection_review", "backup_id": body["backup_id"], "package": package}
        if not tar_bytes.startswith(b"\x1f\x8b"):
            raise ValueError("Unknown wallet payload format")
        return _stage_decrypted_snapshot(root, session, body["backup_id"], tar_bytes)

    # Demo operations reuse the same gateway and fixed server data root.
    if path in {"/api/runtime/status", "/api/workflow/collect", "/api/workflow/candidates",
                "/api/unified/publish", "/api/workflow/context-preview"} or (
        path.startswith("/api/workflow/candidates/") and path.endswith("/review")
    ):
        from flowmory import demo_workflow

        if method == "GET" and path == "/api/runtime/status":
            return demo_workflow.runtime_status(root)
        if method == "GET" and path == "/api/workflow/candidates":
            if local_tools._demo_config(root).get("demo") is not True and not _is_authenticated(root, auth_header):
                return {"items": []}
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

        skipped = []
        jobs = restore_activation.load_jobs(root, skipped=skipped)
        visible = []
        for stored_job in jobs:
            if not _restore_job_owned_by(stored_job, session, root):
                continue
            try:
                job = _restore_job_for(root, stored_job["restore_job_id"])
                if job:
                    visible.append(_restore_job_response(root, job, summary=True))
            except (OSError, ValueError):
                skipped.append(stored_job["restore_job_id"])
        return {"jobs": visible, **({"skipped_jobs": len(skipped)}
                                   if skipped and session["kind"] == "local" else {})}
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
        if webauth.handle_me(root, None, auth_header)["kind"] != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access is required")
        if not isinstance(body, dict) or not isinstance(body.get("input"), str):
            raise ValueError("input must be a string")
        return local_tools.resolve_tool_location(root, body["input"], tool_id=body.get("tool_id"))
    if method == "POST" and path == "/api/workspaces/authorize":
        from flowmory import project_id

        if webauth.handle_me(root, body, auth_header)["kind"] != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access is required")
        if (not isinstance(body, dict) or set(body) - {"project_path", "share_with"}
                or not isinstance(body.get("project_path"), str)
                or "share_with" in body and not isinstance(body["share_with"], str)):
            raise ValueError("Select a workspace and optionally an already authorized workspace to share with")
        project = local_tools._safe_project(root, Path(body["project_path"]), writable=False)
        project = local_tools._safe_project(root, project_id.resolve_project_root(project), writable=False)
        sharing = None
        if "share_with" in body:
            peer = local_tools._safe_project(root, Path(body["share_with"]), writable=False)
            sharing = local_tools._safe_project(root, project_id.resolve_project_root(peer), writable=False)
        scoped = project_id.approve_workspace(root, project, share_with=sharing)
        return {"project_id": scoped.project_id, "project_path": scoped.toplevel, "shared": sharing is not None}
    if method == "POST" and path == "/api/workspaces/revoke":
        from flowmory import project_id

        if webauth.handle_me(root, body, auth_header)["kind"] != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access is required")
        if (not isinstance(body, dict) or set(body) != {"project_path", "confirm"}
                or body["confirm"] is not True or not isinstance(body["project_path"], str)):
            raise ValueError("Confirm the exact workspace to stop collecting")
        raw = body["project_path"]
        project = Path(raw)
        if not project.is_absolute() or ".." in project.parts or str(project) != raw or "\0" in raw:
            raise ValueError("An exact approved workspace path is required")
        removed = project_id.revoke_workspace(root, raw)
        return {"status": "revoked" if removed is not None else "already_revoked",
                "project_id": removed, "project_path": raw}
    if method == "POST" and path == "/api/tools/plan":
        if not isinstance(body, dict) or not isinstance(body.get("tool_id"), str) or not isinstance(body.get("project_path"), str):
            raise ValueError("tool_id and project_path must be strings")
        session = webauth.handle_me(root, body, auth_header)
        if body.get("restore_job_id") and body.get("source_project_id"):
            _require_durable_restore_owner(root, body["restore_job_id"], session)
        return local_tools.plan_tool_binding(root, body["tool_id"], body.get("location_id", ""),
                                             project_path=Path(body["project_path"]), home=demo_home,
                                             per_prompt=body.get("per_prompt", False),
                                             restore_job_id=body.get("restore_job_id"),
                                             source_project_id=body.get("source_project_id"),
                                             session_key=hashlib.sha256(auth_header.encode()).hexdigest())
    if method == "POST" and path == "/api/tools/apply":
        if not isinstance(body, dict) or not isinstance(body.get("plan_hash"), str):
            raise ValueError("plan_hash must be a string")
        session = webauth.handle_me(root, body, auth_header)
        restore_job_id = local_tools.restore_binding_plan_job_id(root, body["plan_hash"])
        if restore_job_id:
            _require_durable_restore_owner(root, restore_job_id, session)
        return local_tools.apply_tool_binding(root, body["plan_hash"], home=demo_home,
                                              session_key=hashlib.sha256(auth_header.encode()).hexdigest())

    if method == "GET" and path == "/api/source/view":
        from flowmory.source_view import read_published_source

        webauth.handle_me(root, None, auth_header)
        if set(params) != {"claim_id", "release_id"} or any(
            not isinstance(values, list) or len(values) != 1
            or not isinstance(values[0], str) or not values[0].strip()
            for values in params.values()
        ):
            raise ApiError(HTTPStatus.BAD_REQUEST, "E_SOURCE_REQUEST", "Select a current published source")
        return read_published_source(root, params["claim_id"][0], params["release_id"][0])

    if method == "GET" and path == "/api/collection/source":
        from flowmory.collection import source_document
        webauth.handle_me(root, None, auth_header)
        if set(params) != {"item_id", "release_id"} or any(len(v) != 1 or not v[0] for v in params.values()):
            raise ValueError("Select a current collected document")
        try:
            return source_document(root, params['item_id'][0], params['release_id'][0])
        except (OSError, ValueError) as exc:
            raise ApiError(HTTPStatus.CONFLICT, "E_SOURCE_RELEASE", "Collection changed or is unavailable") from exc

    if method == "GET" and path == "/api/refresh/daily":
        from flowmory.refresh_metrics import daily_status
        webauth.handle_me(root, None, auth_header)
        if set(params) - {"day"} or any(len(values) != 1 for values in params.values()):
            raise ValueError("Invalid daily measurement parameters")
        return daily_status(root, day=params.get("day", [None])[0])

    # Independent collection has read-only consumers, with no host write-back.
    if method == "GET" and path in {"/api/collection/status", "/api/collection/read"}:
        from flowmory import collection
        authenticated = _is_authenticated(root, auth_header)
        if path.endswith("/status"):
            return collection.status(root, authenticated=authenticated)
        webauth.handle_me(root, None, auth_header)
        allowed = {"project_id", "task_id", "category", "token_budget", "release_id"}
        if set(params) - allowed or any(len(values) != 1 for values in params.values()):
            raise ValueError("Invalid collection read parameters")
        options = {key: values[0] for key, values in params.items()}
        if "token_budget" in options:
            options["token_budget"] = int(options["token_budget"])
        return collection.read(root, **options)

    if method == "GET" and path == "/api/unified/projects":
        webauth.handle_me(root, None, auth_header)
        from flowmory.unified_products import projects
        return projects(root)

    if method == "GET" and path == "/api/unified/read":
        from flowmory.unified_products import read
        webauth.handle_me(root, None, auth_header)
        allowed = {"project_id", "project_path", "task_id", "category", "token_budget", "release_id", "cursor"}
        if set(params) - allowed or any(len(values) != 1 for values in params.values()):
            raise ValueError("Invalid unified read parameters")
        options = {key: values[0] for key, values in params.items()}
        if "token_budget" in options:
            options["token_budget"] = int(options["token_budget"])
        return read(root, **options)

    # Entry 1: Tool automation & workflow
    if method == "GET" and path == "/api/unified/status":
        from flowmory.unified_view import unified_status
        authenticated = _is_authenticated(root, auth_header)

        try:
            offset = int(params.get("offset", ["0"])[0])
        except (ValueError, IndexError) as exc:
            raise ValueError("Invalid memory offset") from exc
        if offset < 0:
            raise ValueError("Memory offset must be nonnegative")
        try:
            return unified_status(root, offset=offset, authenticated=authenticated)
        except ValueError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_UNIFIED_RELEASE", str(exc)) from exc
    if method == "GET" and path in {"/api/tools/discover", "/api/tools/probe"}:
        discovery = local_tools.discover(root, home=demo_home)
        if local_tools._demo_config(root).get("demo") is not True and not _is_authenticated(root, auth_header):
            discovery.pop("workflow", None)
            discovery["manual_inputs"] = []
            minimal_tools = []
            for tool in discovery.get("tools") or []:
                if not isinstance(tool, dict):
                    continue
                probe = tool.get("host_probe") if isinstance(tool.get("host_probe"), dict) else {}
                minimal_tools.append({
                    "tool_id": tool.get("tool_id"),
                    "display_name": tool.get("display_name"),
                    "discovered": bool(tool.get("discovered")),
                    "configured": bool(tool.get("configured")),
                    "coverage_status": tool.get("coverage_status"),
                    "native_consumption": tool.get("native_consumption"),
                    "host_probe": {"status": probe.get("status")},
                })
            discovery["tools"] = minimal_tools
        return discovery
    if method == "POST" and path == "/api/tools/register":
        if webauth.handle_me(root, None, auth_header)["kind"] != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access is required")
        if not isinstance(body, dict) or not isinstance(body.get("input"), str):
            raise ValueError("input must be a string")
        return local_tools.register(root, body["input"], home=demo_home)
    if method == "POST" and path == "/api/tools/bind":
        raise ValueError(
            "Direct tool binding is disabled; preview a plan at /api/tools/plan and confirm at /api/tools/apply"
        )
    if method == "GET" and path == "/api/workflow/status":
        project_id = params.get("project_id", [None])[0]
        if local_tools._demo_config(root).get("demo") is not True and not _is_authenticated(root, auth_header):
            return {"recent_results": [], "pending_risks": []}
        return local_tools.workflow_status(root, project_id=project_id)

    # V1 Item 3 Group 1: Versioned Dual-Document Manual & Whole-Release Rollback
    if path.startswith("/api/releases/"):
        from flowmory import release_versions

        webauth.handle_me(root, body if method == "POST" else None, auth_header)
        try:
            if method == "GET" and path == "/api/releases/list":
                if set(params) - {"project_id"} or any(len(v) != 1 for v in params.values()):
                    raise ValueError("Invalid release list parameters")
                proj_filter = (params.get("project_id") or [None])[0] or None
                return {
                    "active_release_id": release_versions._active_release_id(root),
                    "releases": release_versions.list_releases(root, project_id=proj_filter),
                    "version_lock": release_versions.version_lock_status(root),
                }
            if method == "GET" and path == "/api/releases/diff":
                if set(params) - {"from", "to", "project_id"} or any(len(v) != 1 for v in params.values()):
                    raise ValueError("Invalid release diff parameters")
                from_id = (params.get("from") or [""])[0].strip()
                to_id = (params.get("to") or [""])[0].strip()
                if not from_id or not to_id:
                    raise ValueError("Both 'from' and 'to' release IDs are required")
                proj_filter = (params.get("project_id") or [None])[0] or None
                return release_versions.diff_releases(root, from_id, to_id, project_id=proj_filter)
            if method == "GET" and path == "/api/releases/archive":
                if set(params) - {"project_id"} or any(len(v) != 1 for v in params.values()):
                    raise ValueError("Invalid archive parameters")
                proj_filter = (params.get("project_id") or [None])[0] or None
                return release_versions.read_filtered_archive(root, project_id=proj_filter)
            if method == "GET" and path == "/api/releases/change-ledger":
                if set(params) - {"project_id"} or any(len(v) != 1 for v in params.values()):
                    raise ValueError("Invalid change ledger parameters")
                proj_filter = (params.get("project_id") or [None])[0] or None
                return release_versions.read_filtered_change_ledger(root, project_id=proj_filter)
            if method == "POST" and path == "/api/releases/rollback/preview":
                if not isinstance(body, dict) or not isinstance(body.get("target_release_id"), str):
                    raise ValueError("target_release_id must be a string")
                return release_versions.plan_rollback(root, body["target_release_id"].strip())
            if method == "POST" and path == "/api/releases/rollback/apply":
                if not isinstance(body, dict) or not isinstance(body.get("target_release_id"), str):
                    raise ValueError("target_release_id must be a string")
                if "expected_current_release_id" not in body:
                    raise ValueError("expected_current_release_id is required; preview rollback first")
                expected_current = body.get("expected_current_release_id")
                if expected_current is not None and not isinstance(expected_current, str):
                    raise ValueError("expected_current_release_id must be a string or null")
                lock_flag = body.get("lock", True)
                if not isinstance(lock_flag, bool):
                    raise ValueError("lock must be a boolean")
                target_sha = body.get("expected_target_sha256")
                if target_sha is not None and (not isinstance(target_sha, str)
                                               or not re.fullmatch(r"[0-9a-f]{64}", target_sha)):
                    raise ValueError("expected_target_sha256 must be a release digest")
                result = release_versions.apply_rollback(
                    root,
                    body["target_release_id"].strip(),
                    lock=lock_flag,
                    expected_current_release_id=expected_current.strip() if isinstance(expected_current, str) else None,
                    **({"expected_target_sha256": target_sha} if target_sha is not None else {}),
                )
                if result.get("status") == "conflict":
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "E_RELEASE_CONFLICT",
                        "Active release changed after preview; preview again",
                        detail=result,
                    )
                if result.get("status") == "blocked":
                    raise ApiError(
                        HTTPStatus.CONFLICT,
                        "E_ROLLBACK_BLOCKED",
                        f"Rollback blocked: {result.get('reason') or 'not_eligible'}",
                        detail=result,
                    )
                return result
            if method == "POST" and path == "/api/releases/unlock":
                return release_versions.unlock_version(root)
            raise KeyError(path)
        except PermissionError as exc:
            raise ApiError(HTTPStatus.FORBIDDEN, "E_FORBIDDEN", str(exc)) from exc
        except FileNotFoundError as exc:
            raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", str(exc)) from exc

    # V1 Item 3 Group 2: 3-Step Project Sync Gate (Preview -> Confirm -> Remove)
    if path.startswith("/api/project-sync/"):
        from flowmory import memory_federation, project_sync

        session, kind, session_id = webauth._require_session(root, auth_header)
        sid_part = ":".join(map(str, session_id)) if isinstance(session_id, tuple) else str(session_id)
        session_key = f"{kind}:{session.get('wallet', '')}:{sid_part}"
        try:
            if method == "GET" and path == "/api/project-sync/status":
                release = memory_federation._load_release(root, require_digest=True)
                active_rid = release.get("release_id") if release.get("status") != "paused" else None
                discovery = local_tools.discover(root, home=demo_home)
                tool_states = [
                    {
                        "tool_id": t.get("tool_id"),
                        "display_name": t.get("display_name") or t.get("tool_id"),
                        "installed": bool(t.get("installed")),
                        "configured": bool(t.get("configured")),
                        "pending_host_trust": bool(
                            (t.get("bound_receipt") or {}).get("status") == "awaiting_host_trust"
                            or (t.get("bound_receipt") or {}).get("requires_host_trust")
                        ),
                        "verified_read": bool((t.get("native_consumption") or {}).get("context_verified")),
                        "diagnostic_readback": bool(t.get("readback_verified")
                                                    or t.get("coverage_status") == "verified_callbacks"),
                        "host_trust_hint": (t.get("bound_receipt") or {}).get("host_trust_hint") or "",
                    }
                    for t in (discovery.get("tools") or [])
                    if isinstance(t, dict)
                ]
                return {
                    "active_release_id": active_rid,
                    "projects": project_sync.list_sync_status(
                        root, active_release_id=active_rid, include_unassigned_ledger=True,
                    ),
                    "tools": tool_states,
                    "allowed_targets": list(project_sync.ALLOWED_TARGETS),
                    "default_targets": list(project_sync.DEFAULT_TARGETS),
                }
            if method == "POST" and path == "/api/project-sync/preview":
                if not isinstance(body, dict) or not isinstance(body.get("project_path"), str):
                    raise ValueError("project_path must be a string")
                raw_targets = body.get("targets")
                targets = tuple(raw_targets) if isinstance(raw_targets, list) else project_sync.DEFAULT_TARGETS
                plan = project_sync.plan_project_sync(
                    root,
                    Path(body["project_path"]),
                    targets=targets,
                    issue_ticket=True,
                    session_key=session_key,
                )
                return project_sync.sanitize_plan_for_web(plan)
            if method == "POST" and path == "/api/project-sync/confirm":
                if not isinstance(body, dict) or not isinstance(body.get("project_path"), str):
                    raise ValueError("project_path must be a string")
                plan_hash = body.get("plan_hash")
                if not isinstance(plan_hash, str) or not plan_hash.strip():
                    raise ValueError("plan_hash confirmation ticket is required")
                raw_targets = body.get("targets")
                targets = tuple(raw_targets) if isinstance(raw_targets, list) else project_sync.DEFAULT_TARGETS
                return project_sync.apply_project_sync(
                    root,
                    Path(body["project_path"]),
                    targets=targets,
                    plan_hash=plan_hash.strip(),
                    require_ticket=True,
                    session_key=session_key,
                )
            if method == "POST" and path == "/api/project-sync/remove/preview":
                if not isinstance(body, dict) or not isinstance(body.get("project_path"), str):
                    raise ValueError("project_path must be a string")
                raw_targets = body.get("targets")
                targets = tuple(raw_targets) if isinstance(raw_targets, list) else project_sync.DEFAULT_TARGETS
                plan = project_sync.plan_remove_project_sync(
                    root,
                    Path(body["project_path"]),
                    targets=targets,
                    issue_ticket=True,
                    session_key=session_key,
                )
                return project_sync.sanitize_plan_for_web(plan)
            if method == "POST" and path == "/api/project-sync/remove/confirm":
                if not isinstance(body, dict) or not isinstance(body.get("project_path"), str):
                    raise ValueError("project_path must be a string")
                plan_hash = body.get("plan_hash")
                if not isinstance(plan_hash, str) or not plan_hash.strip():
                    raise ValueError("plan_hash confirmation ticket is required")
                raw_targets = body.get("targets")
                targets = tuple(raw_targets) if isinstance(raw_targets, list) else project_sync.DEFAULT_TARGETS
                return project_sync.remove_project_sync(
                    root,
                    Path(body["project_path"]),
                    targets=targets,
                    plan_hash=plan_hash.strip(),
                    require_ticket=True,
                    session_key=session_key,
                )
            raise KeyError(path)
        except PermissionError as exc:
            raise ApiError(HTTPStatus.FORBIDDEN, "E_FORBIDDEN", str(exc)) from exc
        except project_sync.SyncNeedsReviewError as exc:
            raise ApiError(
                HTTPStatus.CONFLICT,
                "E_SYNC_NEEDS_REVIEW",
                str(exc),
                detail={"project_id": exc.project_id, "rollback_errors": exc.rollback_errors},
            ) from exc

    # V1 Item 4 Group 1: Scheduled Automatic Encrypted Backup
    if path.startswith("/api/auto-backup/"):
        from flowmory import auto_backup

        webauth.handle_me(root, body if method == "POST" else None, auth_header)
        if method == "GET" and path == "/api/auto-backup/status":
            return auto_backup.get_status(root)
        if method == "POST" and path == "/api/auto-backup/policy":
            if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
                raise ValueError("enabled must be a boolean")
            interval_hours = body.get("interval_hours", auto_backup.DEFAULT_INTERVAL_HOURS)
            retention_count = body.get("retention_count", auto_backup.DEFAULT_RETENTION_COUNT)
            policy = auto_backup.update_policy(
                root,
                enabled=body["enabled"],
                interval_hours=interval_hours,
                retention_count=retention_count,
            )
            return {"policy": policy, "status": auto_backup.get_status(root)}
        if method == "POST" and path == "/api/auto-backup/run":
            fields = body if isinstance(body, dict) else {}
            force = fields.get("force", True)
            if type(force) is not bool:
                raise ValueError("force must be a boolean")
            return auto_backup.run_scheduled_backup(root, force=force)
        raise KeyError(path)

    # V1 Item 4 Group 2: Post-Restore Folder Relocation Wizard (Preview -> Confirm)
    if path.startswith("/api/restore/relocate/"):
        from flowmory import restore_relocate

        session, kind, session_id = webauth._require_session(root, auth_header)
        sid_part = ":".join(map(str, session_id)) if isinstance(session_id, tuple) else str(session_id)
        session_key = f"{kind}:{session.get('wallet', '')}:{sid_part}"
        owner = {**session, "kind": kind}
        try:
            if method == "GET" and path == "/api/restore/relocate/status":
                restore_job_id = (params.get("restore_job_id") or [""])[0].strip()
                _require_durable_restore_owner(root, restore_job_id, owner)
                return restore_relocate.list_relocation_status(root, restore_job_id)
            if method == "POST" and path == "/api/restore/relocate/preview":
                if not isinstance(body, dict):
                    raise ValueError("JSON object body required")
                restore_job_id = body.get("restore_job_id")
                source_project_id = body.get("source_project_id")
                target_path = body.get("target_path")
                if not all(isinstance(v, str) and v.strip() for v in (restore_job_id, source_project_id, target_path)):
                    raise ValueError("restore_job_id, source_project_id, and target_path must be non-empty strings")
                _require_durable_restore_owner(root, restore_job_id.strip(), owner)
                return restore_relocate.plan_relocation(
                    root,
                    restore_job_id=restore_job_id.strip(),
                    source_project_id=source_project_id.strip(),
                    target_path=Path(target_path.strip()),
                    session_key=session_key,
                )
            if method == "POST" and path == "/api/restore/relocate/confirm":
                if not isinstance(body, dict) or not isinstance(body.get("plan_hash"), str) or not body["plan_hash"].strip():
                    raise ValueError("plan_hash confirmation ticket is required")
                return restore_relocate.confirm_relocation(
                    root,
                    plan_hash=body["plan_hash"].strip(),
                    session_key=session_key,
                )
            raise KeyError(path)
        except PermissionError as exc:
            raise ApiError(HTTPStatus.FORBIDDEN, "E_FORBIDDEN", str(exc)) from exc

    # Entry 2: Local or verified-wallet authentication
    if method == "POST" and path == "/api/auth/local":
        return webauth.handle_local(root, body)
    if method == "POST" and path == "/api/auth/wallet/nonce":
        return webauth.handle_wallet_nonce(root, body)
    if method == "POST" and path == "/api/auth/wallet/verify":
        return webauth.handle_wallet_verify(root, body)
    if method == "GET" and path == "/api/auth/me":
        return webauth.handle_me(root, body, auth_header)

    # Entry 2: Vault & Key Store
    if method == "GET" and path == "/api/vault/status":
        if not auth_header:
            initialized = key_store.get_vault_status(root)["initialized"]
            return {"initialized": initialized, "unlocked": False}
        _session, _kind, session_id = webauth._require_session(root, auth_header)
        return key_store.get_vault_status(root, session_id=session_id)
    if method == "POST" and path == "/api/vault/setup":
        webauth.handle_me(root, body, auth_header)
        if key_store.get_vault_status(root)["initialized"]:
            raise ApiError(HTTPStatus.CONFLICT, "E_VAULT_EXISTS", "This runtime already has a vault")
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
        session, _, session_id = webauth._require_session(root, auth_header)
        fields = body if isinstance(body, dict) else {}
        key_store.lock_vault(root, fields.get("key_handle", ""), session_id=session_id,
                             session_wallet=session["wallet"], vault_id=fields.get("vault_id"))
        return {"ok": True}

    # Entry 2: Backup Jobs & List
    if method == "GET" and path == "/api/backup/list":
        session = webauth.handle_me(root, body, auth_header)
        wallet_scope = None if session.get("kind") == "local" else session["wallet"]
        if params.get("include_index_status") == ["1"]:
            return backup.backup_catalog(root, wallet=wallet_scope)
        return backup.list_backups(root, wallet=wallet_scope)

    if method == "POST" and path == "/api/backup/index-repair":
        session = webauth.handle_me(root, body, auth_header)
        if session.get("kind") != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access is required")
        return backup.repair_backup_index(root)

    if method == "GET" and path == "/api/backup/download":
        session = webauth.handle_me(root, body, auth_header)
        backup_id = _snapshot_id((params.get("backup_id") or [None])[0])
        records = backup.list_backups(root, wallet=None if session.get("kind") == "local" else session["wallet"])
        record = next((item for item in records if item.get("backup_id") == backup_id
                       and backup._valid_backup_record(item)), None)
        if record is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", "Snapshot not found for this session")
        package, _used_replica = backup.read_saved_package(
            root, record, max_bytes=MAX_BACKUP_BYTES, format3_only=True,
        )
        digest = hashlib.sha256(package).hexdigest()
        return {
            "format": backup.EXPORT_FORMAT,
            "backup_id": backup_id,
            "encrypted_payload_b64": base64.b64encode(package).decode("ascii"),
            "sha256": digest,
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
        session, kind, session_id = webauth._require_session(root, auth_header)
        fields = body if isinstance(body, dict) else {}
        wallet = session.get("wallet", "local_wallet")

        mode = fields.get("mode", "local")
        if kind == "local" and mode != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local sessions only support local backups")
        if mode == "remote":
            raise ApiError(HTTPStatus.NOT_IMPLEMENTED, "E_REMOTE_BACKUP_DISABLED", "Remote backup is not enabled")
        if mode != "local":
            raise ValueError("Unsupported backup mode")
        vault_id = fields.get("vault_id")
        key_handle = fields.get("key_handle")
        if kind == "local" and not key_handle:
            raise ValueError("Local backups require an unlocked vault key_handle")

        if "packed_ciphertext_base64" in fields:
            raise ApiError(HTTPStatus.BAD_REQUEST, "E_UNVERIFIED_BACKUP",
                           "Prepacked backup creation is not supported. Provide a vault key handle or wallet signature.")

        if not key_handle and "signature" not in fields:
            raise ValueError("Must provide either key_handle or wallet signature")

        if key_handle:
            key = key_store.get_vault_key(root, key_handle, session_id=session_id,
                                          session_wallet=wallet, vault_id=vault_id)
            R, vault_id = key.root_key, key.vault_id
        else:
            sig_hex = str(fields["signature"]).strip()
            sig_bytes = webauth.verify_wallet_derivation_signature(wallet, sig_hex)
            R = backup.derive_key_from_signature(sig_bytes)

        bundle = _checked_snapshot_bundle(root)
        snapshot_id = backup.new_snapshot_id(root, bundle["sha256"])
        tar_bytes = bundle["tar_bytes"]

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

        _BACKUP_JOBS[job_id]["stage"] = "snapshot_frozen"
        _BACKUP_JOBS[job_id]["stage"] = "encrypted"

        pkg_bytes, _ = backup.encrypt_format3(
            tar_bytes, R, vault_id=vault_id or "vlt_default", snapshot_id=snapshot_id
        )

        if len(pkg_bytes) > MAX_BACKUP_BYTES:
            _BACKUP_JOBS[job_id].update({"stage": "failed", "status": "failed"})
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "E_BACKUP_LIMIT",
                           "Backup exceeds the encrypted package size limit")
        record = {
            "backup_id": snapshot_id,
            "wallet": wallet,
            "snapshot_hash": bundle["sha256"],
            "byte_size": len(pkg_bytes),
            "created_at": bundle["created_at"],
            "tx_hash": None,
            "manifest": bundle["manifest"],
        }
        try:
            record = backup.save_snapshot_record(root, record, pkg_bytes)
        except (OSError, ValueError):
            _BACKUP_JOBS[job_id].update({"stage": "failed", "status": "failed"})
            raise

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
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        question = fields.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise ValueError("question must contain 1 to 2,000 characters")
        project_path = fields.get("project_path")
        if project_path is not None and (not isinstance(project_path, str) or len(project_path) > 4096):
            raise ValueError("project_path must be a string of at most 4,096 characters")
        scope = fields.get("scope")
        if scope is not None and scope not in ("owner", "project", "global-only"):
            raise ValueError("Invalid recall scope")
        if scope == "owner" and session["kind"] != "local":
            raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Local owner access is required")
        if scope in ("owner", "global-only") and project_path:
            raise ValueError("This recall scope must not select a project path")
        release_id = fields.get("release_id")
        if release_id is not None and (not isinstance(release_id, str) or not release_id or len(release_id) > 128):
            raise ValueError("Invalid recall release")
        limit = fields.get("limit", 6)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("limit must be an integer between 1 and 20")
        mode = fields.get("mode", "compact")
        if mode not in {"compact", "deep"}:
            raise ValueError("mode must be compact or deep")
        native_trace = fields.get("native_trace")
        if native_trace is not None:
            if not isinstance(native_trace, dict) or set(native_trace) != {"restore_job_id", "session_id"}:
                raise ValueError("native_trace requires restore_job_id and session_id")
            _require_durable_restore_owner(root, native_trace.get("restore_job_id"), session)
        from flowmory import memory_api

        return memory_api.recall(
            root,
            question.strip(),
            project_path=project_path.strip() if project_path and project_path.strip() else None,
            limit=limit,
            mode=mode,
            **({"scope": scope} if scope is not None else {}),
            **({"release_id": release_id} if release_id is not None else {}),
            **({"native_trace": native_trace} if native_trace is not None else {}),
        )

    if method == "POST" and path == "/api/restore/prepare":
        session = webauth.handle_me(root, body, auth_header)
        fields = body if isinstance(body, dict) else {}
        if fields.get("format") not in (None, backup.EXPORT_FORMAT):
            raise ValueError("Snapshot format belongs to another product")
        backup_id = _snapshot_id(fields.get("backup_id"))

        R = None
        handle_key = None
        if fields.get("key_handle"):
            with webauth.vault_unlock_guard(root, auth_header) as context:
                handle_key = key_store.get_vault_key(
                    root, fields["key_handle"], session_id=context["session_id"],
                    session_wallet=context["session_wallet"], vault_id=fields.get("vault_id"),
                )
            R = handle_key.root_key
        elif fields.get("recovery_code"):
            R = key_store.decode_recovery_code(fields["recovery_code"])
        elif fields.get("signature"):
            sig_bytes = webauth.verify_wallet_derivation_signature(
                session.get("wallet", ""), str(fields["signature"]).strip()
            )
            R = backup.derive_key_from_signature(sig_bytes)

        if not R:
            raise ValueError("Root key R is required (provide key_handle, recovery_code, or signature)")

        pkg_bytes = None
        legacy = None
        if fields.get("encrypted_payload_b64"):
            encoded_payload = fields["encrypted_payload_b64"]
            max_encoded_bytes = ((MAX_BACKUP_BYTES + 2) // 3) * 4
            if not isinstance(encoded_payload, str) or len(encoded_payload) > max_encoded_bytes:
                raise ValueError("Snapshot exceeds the 16 MB encrypted package limit")
            pkg_bytes = base64.b64decode(encoded_payload, validate=True)
        else:
            wallet_scope = None if session.get("kind") == "local" else session["wallet"]
            records = backup.list_backups(root, wallet=wallet_scope)
            record = next((item for item in records if item.get("backup_id") == backup_id
                           and backup._valid_backup_record(item)), None)
            if record is None:
                legacy = backup.legacy_backup_candidate(root, backup_id, wallet=wallet_scope)
                if legacy is None:
                    raise ApiError(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", "Snapshot not found for this session")
                record = legacy
            pkg_bytes, _used_replica = backup.read_saved_package(
                root, record, max_bytes=MAX_BACKUP_BYTES, allow_unverified_legacy=legacy is not None,
            )

        if len(pkg_bytes) > MAX_BACKUP_BYTES:
            raise ValueError("Snapshot exceeds the 16 MB encrypted package limit")

        if pkg_bytes.startswith(b"LWM3"):
            plain_tar_bytes, _header = backup.decrypt_format3(pkg_bytes, R)
            if handle_key is not None and _header.get("vault_id") != handle_key.vault_id:
                raise PermissionError("Snapshot belongs to another vault")
            if _header.get("snapshot_id") != backup_id:
                raise ValueError("Snapshot identity does not match backup_id")
        else:
            plain_tar_bytes = backup.decrypt_bytes(pkg_bytes, R)

        if legacy is not None and hashlib.sha256(plain_tar_bytes).hexdigest() != legacy["snapshot_hash"]:
            raise ValueError("Legacy backup checksum does not match its metadata")
        staged = _stage_decrypted_snapshot(root, session, backup_id, plain_tar_bytes)
        if legacy is not None:
            try:
                backup.confirm_legacy_ciphertext(root, legacy, pkg_bytes, plain_tar_bytes)
            except (OSError, ValueError):
                staged["backup_index_status"] = "repair_pending"
        return staged

    if method == "POST" and path == "/api/restore/activate":
        raw_session, kind, session_id = webauth._require_session(root, auth_header)
        session = {**raw_session, "kind": kind}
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
        except restore_activation.RestoreWithdrawalConflict as exc:
            job["status"] = job["stage"] = "staged"
            restore_activation.save_job(root, job)
            raise ApiError(HTTPStatus.CONFLICT, "E_RESTORE_WITHDRAWN_EVIDENCE", str(exc)) from exc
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
        # Revoke any previously unlocked vault handles for this session after restore activation.
        key_store.lock_session(session_id)
        # Stored source-machine receipts do not authorize writes to host projects.
        # Reconfiguration on this machine uses the ordinary preview/approval path.
        rebound_tools = []
        job["status"] = "awaiting_host_readback"
        job["stage"] = "awaiting_host_readback"
        job["activated_at"] = activation.get("activated_at")
        job["files_restored"] = activation["files_restored"]
        job["tools_rebound"] = rebound_tools
        job["quarantined_derived_views"] = activation.get("quarantined_derived_views", [])
        job["rebuilt_release_id"] = activation.get("rebuilt_release_id")
        job["derived_views_rebuilt"] = activation.get("derived_views_rebuilt", False)
        restore_activation.save_job(root, job)
        return {
            "restore_job_id": restore_job_id,
            "job_id": restore_job_id,
            "status": "awaiting_host_readback",
            "files_restored": activation["files_restored"],
            "tools_rebound": rebound_tools,
            "quarantined_derived_views": job["quarantined_derived_views"],
            "rebuilt_release_id": job["rebuilt_release_id"],
            "derived_views_rebuilt": job["derived_views_rebuilt"],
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
        if fields.get("verification_mode") == "native-trace":
            from flowmory import native_restore_trace

            if any(key in fields for key in _RESTORE_UNTRUSTED_PROOF_FIELDS):
                raise ValueError("Native host proof cannot be supplied through the readback endpoint")
            record = native_restore_trace.verify_restored_host(
                root, restore_job_id=restore_job_id, tool_id=fields.get("tool_id"),
                session_id=fields.get("session_id"), marker=fields.get("marker"),
            )
            return {"status": "awaiting_host_readback", "verified": True,
                    "evidence_type": "explicit_native_trace", "evidence": record}
        if fields.get("verification_mode") not in (None, "manual-report"):
            raise ValueError("Unknown readback verification mode")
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


def _require_local_web3_session(root: Path, auth_header: str) -> dict[str, Any]:
    from flowmory import webauth

    session = webauth.handle_me(root, None, auth_header)
    if session["kind"] != "local":
        raise ApiError(HTTPStatus.FORBIDDEN, "E_LOCAL_ONLY", "Wallet backup requires local access")
    return session


def _enabled_web3_config() -> dict[str, Any]:
    from flowmory import web3_backup

    config = web3_backup.config()
    if not config["enabled"]:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "E_WEB3_BACKUP_DISABLED",
                       "Solana Devnet wallet backup is not configured")
    return config


def _checked_snapshot_bundle(root: Path) -> dict[str, Any]:
    from flowmory import backup

    try:
        bundle = backup.create_backup_bundle(
            root, max_files=MAX_BACKUP_FILES,
            max_source_bytes=MAX_EXPANDED_BACKUP_BYTES,
        )
    except backup.BackupLimitError as exc:
        raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "E_BACKUP_LIMIT",
                       "Backup exceeds the supported file count or source size limit") from exc
    except backup.BackupSourceChangedError as exc:
        raise ApiError(HTTPStatus.CONFLICT, "E_BACKUP_SOURCE_CHANGED",
                       "Backup sources changed; retry when writes have finished") from exc
    except backup.BackupWithdrawalError as exc:
        raise ApiError(HTTPStatus.CONFLICT, "E_BACKUP_WITHDRAWAL", str(exc)) from exc
    except OSError as exc:
        raise ApiError(HTTPStatus.CONFLICT, "E_BACKUP_READ",
                       "Backup could not read all required files; check access and retry") from exc
    try:
        _bounded_snapshot_tar(bundle["tar_bytes"])
    except ValueError as exc:
        raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "E_BACKUP_LIMIT",
                       "Backup exceeds the expanded archive size limit") from exc

    return bundle


def _stage_decrypted_snapshot(
    root: Path, session: dict[str, Any], backup_id: str, plain_tar_bytes: bytes
) -> dict[str, Any]:
    """Validate a decrypted archive and register it for explicit activation."""
    from flowmory import backup, restore_activation

    expanded_tar = _bounded_snapshot_tar(plain_tar_bytes)
    restore_job_id = f"rst_{secrets.token_hex(8)}"
    staged_dir = root / ".restore-staging" / restore_job_id
    if staged_dir.resolve() != root.resolve() / ".restore-staging" / restore_job_id:
        raise ValueError("Restore staging directory is unsafe")

    with tarfile.open(fileobj=io.BytesIO(expanded_tar), mode="r:") as tar:
        members = tar.getmembers()
        if len(members) > MAX_BACKUP_ENTRIES:
            raise ValueError("Snapshot exceeds the 20,000 archive entry limit (including the manifest)")
        seen_members = set()
        for member in members:
            canonical = Path(member.name.replace(chr(92), "/")).as_posix().casefold()
            if canonical in seen_members:
                raise ValueError("Duplicate snapshot entry")
            seen_members.add(canonical)
            norm = member.name.replace("\\", "/")
            if norm.startswith("/") or ".." in Path(norm).parts:
                raise PermissionError(f"Zip-Slip path traversal rejected: {member.name}")
            if not (member.isfile() or member.isdir()):
                raise ValueError("Snapshot links and special files are not supported")

        staged_dir.mkdir(parents=True, mode=0o700)
        try:
            staged_dir.parent.chmod(0o700)
            if hasattr(tarfile, "data_filter"):
                tar.extractall(path=staged_dir, filter="data")
            else:
                tar.extractall(path=staged_dir)
            manifest = _verify_staged_snapshot(staged_dir)
            files_count = len(manifest["file_hashes"])
            job = {
                "_root": str(root.resolve()),
                "_wallet": session["wallet"],
                "_session_kind": session["kind"],
                "restore_job_id": restore_job_id,
                "job_id": restore_job_id,
                "backup_id": backup_id,
                "staged_dir": str(staged_dir),
                "files_verified": files_count,
                "files_count": files_count,
                "bundle_sha256": hashlib.sha256(plain_tar_bytes).hexdigest(),
                "manifest": manifest,
                "status": "staged",
                "stage": "awaiting_activation",
                "created_at": backup._now_iso(),
            }
            restore_activation.save_job(root, job)
        except Exception:
            shutil.rmtree(staged_dir, ignore_errors=True)
            raise
    _RESTORE_JOBS[restore_job_id] = job
    return {key: value for key, value in job.items() if not key.startswith("_")}


def _bounded_snapshot_tar(compressed: bytes) -> bytes:
    """Bound gzip expansion before tar parsing or filesystem extraction."""
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        expanded = stream.read(MAX_EXPANDED_BACKUP_BYTES + 1)
    if len(expanded) > MAX_EXPANDED_BACKUP_BYTES:
        raise ValueError("Snapshot exceeds the 128 MB expanded snapshot limit")
    return expanded


def make_handler(root: Path, *, owner_access_code: str | None = None) -> type[BaseHTTPRequestHandler]:
    web_dist = _find_web_dist(root)
    access_code = owner_access_code if owner_access_code is not None else secrets.token_urlsafe(32)
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", access_code):
        raise ValueError("Invalid gateway owner access code")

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
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _check_origin(self) -> None:
            host_header = self.headers.get("Host", "")
            try:
                host = urlparse("http://" + host_header)
                host_port = host.port
                hostname = host.hostname
            except ValueError as exc:
                raise ApiError(HTTPStatus.FORBIDDEN, "E_HOST", "Invalid loopback Host") from exc
            if hostname not in {"localhost", "127.0.0.1", "::1"} or (
                host.username or host.password or host.path or host.query or host.fragment
            ):
                raise ApiError(HTTPStatus.FORBIDDEN, "E_HOST", "Loopback Host required")
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                raise ApiError(HTTPStatus.FORBIDDEN, "E_ORIGIN", "Cross-site requests are not allowed")
            origin = self.headers.get("Origin")
            allowed_ports = set(ALLOWED_UI_PORTS)
            if hasattr(self.server, "server_port"):
                allowed_ports.add(self.server.server_port)
            if host_port:
                allowed_ports.add(host_port)
            if origin:
                try:
                    parsed = urlparse(origin)
                    origin_port = parsed.port
                    origin_host = parsed.hostname
                except ValueError as exc:
                    raise ApiError(HTTPStatus.FORBIDDEN, "E_ORIGIN", "Invalid browser origin") from exc
                if (
                    parsed.scheme != "http"
                    or origin_host not in {"localhost", "127.0.0.1", "::1"}
                    or origin_port not in allowed_ports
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
            path = urlparse(self.path).path
            if path == "/api/web3-backup/prepare-restore":
                from flowmory.web3_backup import MAX_PACKAGE_B64_BYTES

                max_limit = MAX_PACKAGE_B64_BYTES + MAX_BODY_BYTES
            elif path == "/api/v1/decisions/import":
                max_limit = 5 * 1024 * 1024
            elif path == "/api/restore/prepare":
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
            deadline = time.monotonic() + REQUEST_BODY_SECONDS
            payload = bytearray()
            try:
                while len(payload) < length:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError()
                    self.connection.settimeout(min(CONNECTION_IDLE_SECONDS, remaining))
                    chunk = self.rfile.read1(min(64 * 1024, length - len(payload)))
                    if not chunk:
                        raise ValueError("Incomplete JSON body")
                    payload.extend(chunk)
            except TimeoutError as exc:
                raise ApiError(HTTPStatus.REQUEST_TIMEOUT, "E_BODY_TIMEOUT", "Request body timed out") from exc
            finally:
                self.connection.settimeout(CONNECTION_IDLE_SECONDS)
            if path in _DECISION_PATHS or path in _WEB3_POST_PATHS:
                from flowmory.decision_state import decode
                return decode(payload.decode("utf-8"))
            return json.loads(payload.decode("utf-8"))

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
                    self._send_json(HTTPStatus.NOT_FOUND, {
                        "ok": False, "error": {"code": "E_NOT_FOUND", "message": "Asset not found"},
                    })
                    return
            resolved_target = target.resolve()
            if target.is_symlink() or not resolved_target.is_relative_to(dist_path.resolve()) or not resolved_target.is_file():
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": {"code": "E_PATH", "message": "Access denied"}},
                )
                return
            target = resolved_target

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
                parsed = urlparse(self.path)
                if (parsed.path in _OWNER_LOGIN_PATHS | {_WEB3_CONFIG_PATH} | _WEB3_POST_PATHS | _DECISION_PATHS
                        and not ipaddress.ip_address(self.client_address[0]).is_loopback):
                    raise ApiError(HTTPStatus.FORBIDDEN, "E_PEER", "Loopback client required")
                if method == "POST" and parsed.path in _OWNER_LOGIN_PATHS:
                    proof = self.headers.get(OWNER_ACCESS_HEADER, "")
                    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", proof) or not secrets.compare_digest(proof, access_code):
                        raise ApiError(HTTPStatus.FORBIDDEN, "E_OWNER_ACCESS",
                                       "Enter the owner access code from the file printed by the Flowmory gateway")
                body = self._read_body() if method == "POST" else None
                data = _dispatch(
                    root,
                    method,
                    parsed.path,
                    parse_qs(parsed.query, keep_blank_values=True),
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

    from flowmory.harvest import canonical_data_root
    from flowmory.collection import observe, validate_runtime_root
    from flowmory.publication import _write_bytes
    from flowmory.user_scope import ensure_user_scope
    resolved_root = canonical_data_root(resolved_root)
    validate_runtime_root(resolved_root)
    owner_access_code = secrets.token_urlsafe(32)
    server = _LocalHTTPServer((host, port), make_handler(resolved_root, owner_access_code=owner_access_code))
    access_dir = None
    stop_collection = threading.Event()
    collector = None
    try:
        ensure_user_scope(resolved_root)
        # Keep process credentials outside project trees and restored state.
        access_dir = tempfile.TemporaryDirectory(prefix="flowmory-local-access-")
        access_root = Path(access_dir.name).resolve()
        access_name = Path("owner-code")
        _write_bytes(access_root, access_name, (owner_access_code + "\n").encode("ascii"))
        collector = threading.Thread(target=observe, args=(resolved_root, stop_collection),
                                     name="flowmory-collection", daemon=True)
        collector.start()
        print(f"Serving Flowmory at http://{host}:{server.server_port}/ (root={resolved_root})", flush=True)
        print(f"Owner access code file: {access_root / access_name}", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_collection.set()
        if collector is not None and collector.ident is not None:
            collector.join(timeout=1)
        server.server_close()
        if access_dir is not None:
            access_dir.cleanup()
