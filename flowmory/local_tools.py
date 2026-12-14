"""Read-only discovery and retained historical binding authorization.

Native installers are retired. Existing approved receipt/plan/hash evidence is
revalidated with bounded hash-only Python workers, without native configuration
writes or any claim that a model received current context.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flowmory import hub_service
from flowmory.runtime_lock import runtime_locked, runtime_read_locked
from flowmory.tool_registry import ToolRegistry

MANUAL_FILE = Path("state/manual-tools.json")
RECEIPTS_DIR = Path("state/receipts/tools")
_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")


def _load(root: Path) -> list[dict]:
    path = root / MANUAL_FILE
    if path.is_symlink():
        raise PermissionError("Manual tool state cannot be a symlink")
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError("Invalid manual tool state")
    return data


def _safe_source(value: Any) -> dict[str, Any]:
    """Expose bounded provenance fields, never arbitrary host/prompt payloads."""
    if not isinstance(value, dict):
        return {}
    source = {key: value[key][:2048] for key in
              ("kind", "path", "timestamp_basis", "collected_at")
              if isinstance(value.get(key), str)}
    for field, keys in {
        "host_proof": ("integration", "event", "session_id"),
        "delivery": ("format", "context_sha256", "project_id", "stage", "host_mechanism"),
    }.items():
        nested = value.get(field)
        if isinstance(nested, dict):
            source[field] = {key: nested[key][:256] for key in keys
                             if isinstance(nested.get(key), str)}
    return source


def _get_workflow_summary(root: Path, project_id: str | None = None) -> dict[str, Any]:
    """Compile bounded observations for the actual selected project ID."""
    from flowmory.project_id import load_approved_project_map, load_project_map, resolve_bound_project
    root = root.resolve()
    mapping = {**load_project_map(root), **load_approved_project_map(root)}
    demo = _demo_config(root)
    selected_path = demo.get("project_path")
    if project_id:
        selected_path = next((path for path, identity in mapping.items()
                              if identity == project_id
                              and resolve_bound_project(root, path).project_id == project_id), None)
    elif selected_path:
        selected_path = str(Path(selected_path).resolve())
    else:
        selected_path = next(iter(mapping), str(root))
    selected_id = project_id or mapping.get(selected_path or "")
    if selected_path and not project_id:
        try:
            safe = _safe_project(root, Path(selected_path))
            selected_id = resolve_bound_project(root, safe).project_id
        except ValueError:
            pass
    current_project = {
        "id": selected_id, "name": Path(selected_path).name if selected_path else project_id,
        "path": selected_path,
    }

    # Gather recent events and risks from all event buckets (inbox and processed)
    events_root = root / "raw" / "events"
    recent_results: list[dict[str, Any]] = []
    pending_risks: list[str] = []
    last_capture_at: str | None = None
    last_capture_error: str | None = None

    if events_root.exists():
        event_files = sorted(
            events_root.rglob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        seen_events: set[str] = set()
        for ef in event_files:
            try:
                ev = json.loads(ef.read_text(encoding="utf-8"))
                if isinstance(ev, dict):
                    event_project = ev.get("project_id") or mapping.get(str(ev.get("project_path") or ""))
                    if selected_id and event_project != selected_id:
                        continue
                    if not selected_id and selected_path and str(ev.get("project_path") or "") != selected_path:
                        continue
                    identity = str(ev.get("event_id") or ef.stem)
                    if identity in seen_events:
                        continue
                    seen_events.add(identity)
                    ts = ev.get("timestamp") or ev.get("created_at")
                    if not last_capture_at:
                        last_capture_at = ts
                    task = ev.get("task") or ev.get("summary") or "工作结果记录"
                    changes = ev.get("changes") or []
                    verif = ev.get("verification") or ev.get("verifications") or []
                    risks = ev.get("risks") or []
                    open_q = ev.get("open_questions") or []

                    recent_results.append({
                        "event_id": ev.get("event_id") or ef.stem,
                        "project_id": event_project,
                        "project_path": ev.get("project_path"),
                        "session_id": ev["session_id"][:256] if isinstance(ev.get("session_id"), str) else None,
                        "task_id": ev["task_id"][:256] if isinstance(ev.get("task_id"), str) else None,
                        "source": _safe_source(ev.get("source")),
                        "verification_status": ev.get("verification_status")
                        if isinstance(ev.get("verification_status"), str)
                        and ev["verification_status"] in {"passed", "failed", "reported", "unknown"}
                        else "unknown",
                        "evidence_path": str(ef.relative_to(root)),
                        "tool": ev.get("tool", "unknown"),
                        "timestamp": ts,
                        "task": task,
                        "changes": changes,
                        "verification": verif,
                        "risks": risks,
                        "open_questions": open_q,
                    })
                    for r in risks:
                        if r and r not in pending_risks:
                            pending_risks.append(r)
                    for oq in open_q:
                        if oq and oq not in pending_risks:
                            pending_risks.append(oq)
                    if len(recent_results) >= 25:
                        break
            except Exception:
                pass

    latest_cycle = root / "state" / "receipts" / "latest-cycle.json"
    if latest_cycle.is_file():
        try:
            cdata = json.loads(latest_cycle.read_text(encoding="utf-8"))
            if isinstance(cdata, dict) and cdata.get("exit_code", 0) != 0:
                last_capture_error = f"Cycle exit code: {cdata.get('exit_code')}"
        except Exception:
            pass

    return {
        "current_project": current_project,
        "recent_results": recent_results[:5],
        "pending_risks": pending_risks[:5],
        "last_capture_at": last_capture_at,
        "last_capture_error": last_capture_error,
    }


_PROJECT_RULES = {
    "codex-app": ("AGENTS.md",),
    "cursor": (".cursorrules", ".cursor/rules/flowmory.mdc"),
    "claude-code": ("CLAUDE.md",),
    "codex": ("AGENTS.md",),
    "antigravity": ("AGENTS.md",),
    "gemini-cli": ("GEMINI.md",),
    "trae": (".traerules",),
    "opencode": ("OPENCODE.md",),
    "minimax": (".minimax/AGENTS.md",),
}
PLANS_DIR = Path("state/tool-binding-plans")


def _demo_config(root: Path) -> dict[str, Any]:
    path = root / "state/demo-config.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid demo configuration")
    return data


def _app_path(path: Path) -> bool:
    return any(part.lower().endswith(".app") for part in path.parts)


def _safe_project(root: Path, project: Path | None, *, writable: bool = True) -> Path:
    if project is None:
        raise ValueError("An explicit existing project directory is required")
    entered = Path(project).expanduser()
    if not entered.is_absolute():
        raise ValueError("Project directory must be an absolute path")
    resolved = entered.resolve()
    if _app_path(entered) or _app_path(resolved):
        raise ValueError("Cannot bind to application bundle or its contents")
    if not resolved.is_dir():
        raise ValueError("Project directory must exist and be a directory")
    config = _demo_config(root)
    if config:
        allowed = config.get("allowed_binding_roots") or [config.get("project_path")]
        if not isinstance(allowed, list) or not any(
            isinstance(value, str) and resolved.is_relative_to(Path(value).resolve())
            for value in allowed if value
        ):
            raise ValueError("Project directory is outside the authorized demo scope")
    if not os.access(resolved, (os.W_OK if writable else os.R_OK) | os.X_OK):
        raise ValueError(f"Project directory is not {'writable' if writable else 'readable'}")
    return resolved


def _safe_file(project: Path, path: Path, *, writable: bool = True) -> None:
    if not path.is_relative_to(project) or not path.resolve().is_relative_to(project):
        raise ValueError(f"Configuration path escapes project: {path}")
    current = path
    while current != project:
        if current.is_symlink():
            raise ValueError(f"Configuration path cannot be a symlink: {current}")
        current = current.parent
    if path.exists() and not path.is_file():
        raise ValueError(f"Configuration target must be a file: {path}")
    parent = path.parent
    while not parent.exists():
        parent = parent.parent
    access_mode = os.W_OK if writable else os.R_OK
    access_label = "writable" if writable else "readable"
    if not parent.is_dir() or not os.access(parent, access_mode | os.X_OK):
        raise ValueError(f"Configuration directory is not {access_label}: {parent}")
    if path.exists() and not os.access(path, access_mode):
        raise ValueError(f"Configuration file is not {access_label}: {path}")


def _state_file(root: Path, relative: Path) -> Path:
    """Bind owned state ancestors without resolving a link into native files."""
    from flowmory.publication import _directory
    import stat
    if relative.is_absolute() or any(part in {'..', '.'} for part in relative.parts):
        raise ValueError('Binding state path escapes the data root')
    path = root / relative
    try:
        fd = _directory(root, relative.parent)
    except FileNotFoundError:
        return path
    try:
        try:
            if stat.S_ISLNK(os.stat(relative.name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError('Binding state path cannot be a symlink')
        except FileNotFoundError:
            pass
    finally:
        os.close(fd)
    return path


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _file_hash(path: Path) -> str | None:
    """Hash owned evidence safely; native binding files use isolated jobs."""
    from flowmory.backup import _snapshot_stream
    try:
        digest = hashlib.sha256()
        with _snapshot_stream(path) as (stream, _info):
            while chunk := stream.read(1024*1024):
                digest.update(chunk)
        return digest.hexdigest()
    except FileNotFoundError:
        return None


class NativeProofUnavailable(ValueError):
    """A bounded native read yielded no current authorization proof."""
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__('E_NATIVE_PROOF_UNAVAILABLE:' + reason)


def _proof_deadline(deadline: float | None = None) -> float:
    from flowmory.source_capture import BATCH_TIMEOUT_SECONDS
    if deadline is not None and (isinstance(deadline, bool) or not math.isfinite(deadline)):
        raise ValueError('Native proof deadline must be finite')
    budget = time.monotonic() + BATCH_TIMEOUT_SECONDS
    return min(budget, deadline) if deadline is not None else budget


def _proof_native_files(root: Path, tool_id: str, target: str) -> tuple[str, Path, list[Path]]:
    """Native paths are opaque in the parent; the worker verifies their identity."""
    definition = ToolRegistry.load(root).resolve(tool_id)
    if definition is None or not definition.enabled or definition.tool_id not in _PROJECT_RULES:
        raise ValueError('Unknown or disabled tool binding')
    if not isinstance(target, str):
        raise ValueError('Restored project binding is incomplete')
    project = Path(target)
    if not project.is_absolute() or os.path.abspath(target) != target or _app_path(project):
        raise ValueError('Restored project binding target changed')
    return definition.tool_id, project, [project / relative for relative in _PROJECT_RULES[definition.tool_id]]


def _native_proof_hashes(root: Path, tool_id: str, project: Path, files: list[Path], *, deadline: float) -> dict[str, str]:
    from flowmory.source_capture import hash_native_files
    values = hash_native_files(root, tool_id, project, files, deadline=deadline)
    for value in values.values():
        if value.get('status') != 'available':
            raise NativeProofUnavailable(str(value.get('reason') or 'read_error'))
    return {path: value['sha256'] for path, value in values.items()}




def _binding_files(root: Path, tool_id: str, project: Path) -> tuple[str, list[Path]]:
    definition = ToolRegistry.load(root).resolve(tool_id)
    if definition is None:
        raise ValueError(f"Unknown tool_id: {tool_id}")
    canonical = definition.tool_id
    if not definition.enabled or canonical not in _PROJECT_RULES:
        raise ValueError(f"No project binding adapter for tool: {canonical}")
    files = [project / relative for relative in _PROJECT_RULES[canonical]]
    for path in files:
        _safe_file(project, path)
    return canonical, files


def _owned_json_bytes(path: Path, max_bytes: int | None = None) -> bytes:
    from flowmory.backup import _read_snapshot_file
    return _read_snapshot_file(path, max_bytes=max_bytes)


def _restore_binding_receipt(root: Path, restore_job_id: str) -> tuple[Path, dict[str, Any]]:
    """Read durable local activation evidence for an approved restored snapshot."""
    if not isinstance(restore_job_id, str) or not re.fullmatch(r"rst_[0-9a-f]{16}", restore_job_id):
        raise ValueError("Invalid restore_job_id")
    journal = root / ".restore-transaction.json"
    if journal.exists() or journal.is_symlink():
        raise ValueError("Restore transaction is pending; recover before binding a project")
    receipt_path = _state_file(root, Path(".restore-transactions") / restore_job_id / "activation.json")
    _safe_file(root, receipt_path)
    if not receipt_path.is_file() or receipt_path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("A matching approved activation receipt is required")
    try:
        receipt = json.loads(_owned_json_bytes(receipt_path, 4*1024*1024))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("A matching approved activation receipt is required") from exc
    manifest = receipt.get("manifest") if isinstance(receipt, dict) else None
    if (not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or receipt.get("restore_job_id") != restore_job_id
            or receipt.get("status") != "awaiting_host_readback"
            or receipt.get("approved") is not True
            or receipt.get("data_root") != str(root.resolve())
            or not receipt.get("backup_id") or not receipt.get("activated_at")
            or not isinstance(manifest, dict)
            or not isinstance(manifest.get("file_hashes"), dict)):
        raise ValueError("A matching approved activation receipt is required")
    return receipt_path, receipt


@runtime_read_locked
def validated_restored_binding(root: Path, tool_id: str, restore_job_id: str, *,
                               _deadline: float | None = None) -> dict[str, Any]:
    """Revalidate old approval with bounded hash-only native reads, never install."""
    from flowmory.user_scope import ensure_user_scope
    deadline = _proof_deadline(_deadline)
    root = root.resolve()
    ensure_user_scope(root, create=False)
    definition = ToolRegistry.load(root).resolve(tool_id)
    if definition is None or not definition.enabled:
        raise ValueError("Unknown or disabled tool binding")
    canonical = definition.tool_id
    receipt_path = _state_file(root, RECEIPTS_DIR / f"{canonical}.json")
    if receipt_path.is_symlink() or not receipt_path.is_file() or receipt_path.stat().st_size > 1024 * 1024:
        raise ValueError("A matching applied tool binding is required")
    try:
        binding = json.loads(_owned_json_bytes(receipt_path, 1024*1024))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("A matching applied tool binding is required") from exc
    if (not isinstance(binding, dict) or binding.get("tool_id") != canonical
            or binding.get("status") != "configured"
            or binding.get("restore_job_id") != restore_job_id):
        raise ValueError("A matching applied tool binding is required")

    activation_path, activation = _restore_binding_receipt(root, restore_job_id)
    activation_hash = _file_hash(activation_path)
    if binding.get("activation_receipt_sha256") not in (None, activation_hash):
        raise ValueError("Restore activation changed after binding")
    source_id = binding.get("source_project_id")
    target_path = binding.get("target_project_path")
    if (not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", source_id)
            or not isinstance(target_path, str)):
        raise ValueError("Restored project binding is incomplete")
    _expected_tool, project, expected_files = _proof_native_files(root, canonical, target_path)
    if str(project) != target_path or binding.get("target_path") != target_path:
        raise ValueError("Restored project binding target changed")

    from flowmory import project_id

    map_path = _state_file(root, Path("state/project-map.json"))
    approved_map_path = _state_file(root, Path("state/approved-project-map.json"))
    mapping = project_id.load_project_map(root)
    approved_mapping = project_id.load_approved_project_map(root)
    if mapping.get(target_path) != source_id or approved_mapping.get(target_path) != source_id:
        raise ValueError("Restored project binding is no longer approved")

    plan_hash = binding.get("plan_hash")
    if not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash):
        raise ValueError("Applied restore binding plan is missing")
    plan_path = _state_file(root, PLANS_DIR / f"{plan_hash}.json")
    if plan_path.is_symlink() or not plan_path.is_file() or plan_path.stat().st_size > 1024 * 1024:
        raise ValueError("Applied restore binding plan is missing")
    try:
        plan = json.loads(_owned_json_bytes(plan_path, 1024*1024))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Applied restore binding plan is invalid") from exc
    if not isinstance(plan, dict):
        raise ValueError("Applied restore binding plan is invalid")
    plan_payload = {key: value for key, value in plan.items() if key not in {"plan_hash", "plan_id"}}
    if plan_payload.get("status") != "applied":
        raise ValueError("Restore binding plan has not been applied")
    plan_payload["status"] = "installation_planned"
    original_hash = hashlib.sha256(json.dumps(plan_payload, sort_keys=True).encode()).hexdigest()
    if (original_hash != plan_hash or plan.get("plan_hash") != plan_hash
            or plan.get("root") != str(root) or plan.get("tool_id") != canonical
            or plan.get("restore_job_id") != restore_job_id
            or plan.get("source_project_id") != source_id
            or plan.get("target_project_path") != target_path
            or plan.get("project_path") != target_path
            or plan.get("restore_receipt_sha256") != activation_hash
            or binding.get("plan_hash") != plan_hash):
        raise ValueError("Applied restore binding plan does not match its evidence")

    expected_paths = [str(path) for path in expected_files]
    file_hashes = binding.get("file_hashes")
    if (binding.get("written_files") != expected_paths or not isinstance(file_hashes, dict)
            or set(file_hashes) != set(expected_paths)
            or plan.get("files_to_write") != expected_paths):
        raise ValueError("Bound tool configuration files changed")
    if any(not isinstance(file_hashes.get(str(path)), str) for path in expected_files):
        raise ValueError("Bound tool configuration changed after approval")
    observed_hashes = _native_proof_hashes(root, canonical, project, expected_files, deadline=deadline)
    if any(observed_hashes[str(path)] != file_hashes[str(path)] for path in expected_files):
        raise ValueError("Bound tool configuration changed after approval")
    if _file_hash(map_path) is None or _file_hash(approved_map_path) is None:
        raise ValueError("Approved restored project mapping is missing")
    return binding


@runtime_read_locked
def restored_event_authorization_status(
    root: Path, project: dict[str, str] | None, event_path: Path, *,
    _deadline: float | None = None,
) -> dict[str, Any]:
    """Read-only historical authorization result; never a native-context proof."""
    deadline = _proof_deadline(_deadline)
    unavailable = None
    root = root.resolve()
    from flowmory.user_scope import ensure_user_scope
    ensure_user_scope(root, create=False)
    event_path = Path(event_path)
    if (not event_path.is_absolute() or Path(os.path.abspath(event_path)) != event_path
            or not event_path.is_relative_to(root)):
        return {'authorized': False, 'status': 'invalid', 'reason': 'historical_evidence_unavailable'}
    relative = event_path.relative_to(root).as_posix()
    if not re.fullmatch(r"raw/events/(?:inbox|processed)/.+\.json", relative):
        return {'authorized': False, 'status': 'invalid', 'reason': 'historical_evidence_unavailable'}
    try:
        event_path = _state_file(root, Path(relative))
        event = json.loads(_owned_json_bytes(event_path))
    except (OSError, ValueError):
        return {'authorized': False, 'status': 'invalid', 'reason': 'historical_evidence_unavailable'}
    if not isinstance(event, dict) or event.get('project_id') is None:
        return {'authorized': False, 'status': 'invalid', 'reason': 'historical_evidence_unavailable'}

    # Old-path history stays bound to this activated snapshot and current owner.
    directory = _state_file(root, RECEIPTS_DIR)
    if directory.is_symlink() or not directory.is_dir():
        return {'authorized': False, 'status': 'invalid', 'reason': 'historical_evidence_unavailable'}
    for receipt_path in sorted(directory.glob("*.json")):
        if time.monotonic() >= deadline:
            return {'authorized': False, 'status': 'unavailable', 'reason': 'batch_timeout'}
        if receipt_path.is_symlink() or receipt_path.stat().st_size > 1024 * 1024:
            continue
        try:
            receipt = json.loads(_owned_json_bytes(receipt_path, 1024*1024))
            job_id = receipt.get("restore_job_id") if isinstance(receipt, dict) else None
            tool_id = receipt.get("tool_id") if isinstance(receipt, dict) else None
            if not isinstance(job_id, str) or not isinstance(tool_id, str):
                continue
            validated = validated_restored_binding(root, tool_id, job_id, _deadline=deadline)
            if ((project is not None and (
                    validated.get("target_path") != project.get("path")
                    or validated.get("source_project_id") != project.get("id")))
                    or event.get("project_id") != validated.get("source_project_id")):
                continue
            _activation_path, activation = _restore_binding_receipt(root, job_id)
            hashes = activation.get("manifest", {}).get("file_hashes", {})
            if relative.startswith("raw/events/processed/"):
                # The immutable bytes carry event ID and project identity across moves.
                expected = {digest for name, digest in hashes.items()
                            if name.startswith("raw/events/processed/") and name.endswith(".json")
                            and isinstance(digest, str)}
            else:
                expected = {hashes.get(relative)}
            if _file_hash(event_path) in expected:
                return {'authorized': True, 'status': 'authorized', 'reason': None, 'authority': 'restored-history'}
        except NativeProofUnavailable as exc:
            unavailable = exc.reason
            continue
        except (OSError, ValueError, TypeError):
            continue
    return {'authorized': False, 'status': 'unavailable' if unavailable else 'invalid',
            'reason': unavailable or 'historical_evidence_unavailable'}


@runtime_read_locked
def restored_event_authorized(root: Path, project: dict[str, str] | None, event_path: Path, *,
                              _deadline: float | None = None) -> bool:
    """Compatibility bool over the same bounded historical authorization policy."""
    return restored_event_authorization_status(root, project, event_path, _deadline=_deadline)['authorized']


def _restore_source_mapping(root: Path, restore_job_id: str, source_project_id: str) -> tuple[Path, dict[str, str]]:
    if (not isinstance(source_project_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", source_project_id)):
        raise ValueError("Invalid source_project_id")
    from flowmory import project_id

    map_path = _state_file(root, Path("state/project-map.json"))
    mapping = project_id.load_project_map(root)
    if source_project_id not in _restore_source_ids(root, restore_job_id):
        raise ValueError("Source project is not present in the activated snapshot")
    return map_path, mapping


def _restore_source_ids(root: Path, restore_job_id: str) -> set[str]:
    """Resolve this snapshot's immutable source identities after safe relocation."""
    from flowmory.project_memory import _stable_event_id, load_processed_events
    from flowmory.user_scope import ensure_user_scope

    _, receipt = _restore_binding_receipt(root, restore_job_id)
    hashes = receipt["manifest"]["file_hashes"]
    allowed_hashes = {digest for name, digest in hashes.items()
                      if name.startswith("raw/events/processed/") and name.endswith(".json")
                      and isinstance(digest, str)}
    owner = ensure_user_scope(root, create=False)
    by_hash: dict[str, list[dict[str, Any]]] = {}
    id_counts: dict[str, int] = {}
    for path, event in load_processed_events(root):
        digest = _file_hash(path)
        owner_matches = all(event.get(key) in (None, owner) for key in ("owner_id", "user_id"))
        if owner_matches or digest in allowed_hashes:
            identity = _stable_event_id(event)
            id_counts[identity] = id_counts.get(identity, 0) + 1
        if digest in allowed_hashes and path.stat().st_size <= 4 * 1024 * 1024:
            by_hash.setdefault(digest, []).append(event)
    identities = set()
    for name, expected in receipt["manifest"]["file_hashes"].items():
        if not isinstance(name, str) or not name.startswith("raw/events/processed/") or not name.endswith(".json"):
            continue
        matches = by_hash.get(expected, []) if isinstance(expected, str) else []
        if len(matches) != 1 or id_counts.get(_stable_event_id(matches[0])) != 1:
            raise ValueError("Restored snapshot source is missing, changed or ambiguous")
        identity = matches[0].get("project_id")
        if isinstance(identity, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", identity):
            identities.add(identity)
    return identities


@runtime_read_locked
def restore_project_sources(root: Path, restore_job_id: str) -> dict[str, Any]:
    """List source identities from this snapshot; current paths supply labels only."""
    root = root.resolve()
    identities = _restore_source_ids(root, restore_job_id)
    from flowmory import project_id

    _safe_file(root, root / "state/project-map.json")
    labels: dict[str, str] = {}
    for source_path, identity in project_id.load_project_map(root).items():
        label = Path(source_path).name if isinstance(source_path, str) else ""
        label = "".join(char for char in label if char.isprintable())[:128]
        labels.setdefault(identity, label or identity)
    return {"restore_job_id": restore_job_id, "projects": [
        {"source_project_id": identity, "label": labels.get(identity, identity)}
        for identity in sorted(identities)
    ]}


def restore_binding_plan_job_id(root: Path, plan_hash: str) -> str | None:
    """Return the restore job behind a server-stored binding plan, if any."""
    if not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash):
        return None
    path = _state_file(root.resolve(), PLANS_DIR / f"{plan_hash}.json")
    if not path.is_file():
        return None
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(plan, dict) or plan.get("plan_hash") != plan_hash:
        return None
    job_id = plan.get("restore_job_id")
    if isinstance(job_id, str) and job_id:
        return job_id
    return None


def restore_binding_plan_requires_session(root: Path, plan_hash: str) -> bool:
    """Identify a server-stored restore plan so the gateway can require a session."""
    return restore_binding_plan_job_id(root, plan_hash) is not None


def _restore_binding_context(
    root: Path, plan: dict[str, Any], project: Path,
) -> tuple[Path, bytes | None, Path, bytes | None]:
    """Recheck the exact restore, source map and target identity stored in a plan."""
    restore_job_id = plan.get("restore_job_id")
    source_project_id = plan.get("source_project_id")
    if not restore_job_id:
        return Path(), None, Path(), None
    if not source_project_id:
        raise ValueError("restore_job_id and source_project_id must be selected together")
    receipt_path, _receipt = _restore_binding_receipt(root, restore_job_id)
    if _file_hash(receipt_path) != plan.get("restore_receipt_sha256"):
        raise ValueError("Restore activation changed after preview; create a new plan")
    map_path = _state_file(root, Path("state/project-map.json"))
    if _file_hash(map_path) != plan.get("project_map_before_hash"):
        raise ValueError("Source project mapping changed after preview; create a new plan")
    from flowmory import project_id

    approved_map_path = _state_file(root, Path("state/approved-project-map.json"))
    if _file_hash(approved_map_path) != plan.get("approved_project_map_before_hash"):
        raise ValueError("Approved project mapping changed after preview; create a new plan")
    _map_path, _mapping = _restore_source_mapping(root, restore_job_id, source_project_id)
    target_identity_path = str(project_id.resolve_project_root(project))
    if target_identity_path != plan.get("target_project_path"):
        raise ValueError("Target project path changed after preview; create a new plan")
    return (
        map_path, map_path.read_bytes() if map_path.is_file() else None,
        approved_map_path, approved_map_path.read_bytes() if approved_map_path.is_file() else None,
    )


def _planned_content(path: Path, block: str, *, cursor: bool) -> str:
    """Render the managed block once for both preview and exact application."""
    from flowmory import adapters
    from flowmory.project_sync import _find_standalone_fences
    existing = _owned_json_bytes(path, 2 * 1024 * 1024).decode("utf-8") if path.is_file() else ""
    if _find_standalone_fences(existing):
        raise ValueError("This target already has a Project Sync entry. Use Project Sync to manage it.")
    start, end = adapters.MARKER_START, adapters.MARKER_END
    section = block.rstrip()
    if cursor and path.suffix != ".mdc":
        inner = section
        if inner.startswith(adapters.MARKER_START) and inner.endswith(adapters.MARKER_END):
            inner = inner[len(adapters.MARKER_START):-len(adapters.MARKER_END)].strip()
        start, end = "<!-- FLOWMORY:CURSOR:START -->", "<!-- FLOWMORY:CURSOR:END -->"
        section = f"{start}\n{inner}\n{end}"
    elif adapters.SHELL_MARKER_START in existing and start not in existing:
        start, end = adapters.SHELL_MARKER_START, adapters.SHELL_MARKER_END
    if existing.count(start) != existing.count(end) or existing.count(start) > 1:
        raise ValueError(f"Incomplete managed configuration block: {path}")
    eol = "\r\n" if "\r\n" in existing else "\n"
    section = section.replace("\n", eol)
    if start in existing:
        before, _, remainder = existing.partition(start)
        _, closing, after = remainder.partition(end)
        if not closing:
            raise ValueError(f"Incomplete managed configuration block: {path}")
        return before + section + after
    separator = eol if existing.endswith(eol) else eol * 2
    return (existing + separator if existing else "") + section + eol


def bind_tool(root: Path, tool_id: str, *, target_path: Path | None = None,
              home: Path | None = None) -> dict[str, Any]:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def rebind_all(root: Path, *, home: Path | None = None) -> list[str]:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def _demo_delivery(root: Path, tools: list[dict[str, Any]]) -> None:
    """Native callbacks prove preparation/capture; controller evidence proves actual use."""
    if _demo_config(root).get("demo") is not True:
        return
    from flowmory.capability_proof import (
        latest_proof_receipts, is_proof_source, is_within_window,
        build_event_location_index, _evidence_file,
    )
    from flowmory.memory_federation import RELEASE_PATH
    project_id = _get_workflow_summary(root)["current_project"]["id"]
    try:
        status_path = _state_file(root.resolve(), Path("state/demo-native-status.json"))
        native = json.loads(status_path.read_text(encoding="utf-8")) if status_path.is_file() else {}
        release_path = _state_file(root.resolve(), RELEASE_PATH)
        release = json.loads(release_path.read_text(encoding="utf-8")) if release_path.is_file() else {}
    except (OSError, ValueError):
        native, release = {}, {}
    if not isinstance(native, dict):
        native = {}
    if not isinstance(release, dict):
        release = {}
    event_index = build_event_location_index(root)
    for tool in tools:
        read, write = latest_proof_receipts(root, tool=tool["tool_id"],
                                           expected_project_id=project_id, event_index=event_index)
        def callback(receipt: Any) -> dict[str, Any] | None:
            if receipt is None:
                return None
            data = receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
            if (not isinstance(data, dict) or data.get("status") != "verified"
                    or not is_proof_source(str(data.get("source") or ""))
                    or not is_within_window(data)):
                return None
            try:
                evidence = _evidence_file(root, data["evidence_path"], event_index=event_index)
                if evidence is None:
                    return None
                event = json.loads(evidence.read_text(encoding="utf-8"))
                if not isinstance(event, dict) or event.get("project_id") != project_id:
                    return None
                return event
            except (OSError, ValueError, KeyError, TypeError):
                return None
        read_event, write_event = callback(read), callback(write)
        record = native.get(tool["tool_id"], native.get(tool["tool_id"].replace("-", "_"), {}))
        verified = False
        if isinstance(record, dict) and record.get("readback_verified") is True and read_event:
            session = record.get("session_id")
            evidence_value = record.get("readback_evidence_path") or record.get("evidence_path")
            if (isinstance(session, str) and session and session == read_event.get("session_id")
                    and isinstance(record.get("release_id"), str) and record["release_id"]
                    and record["release_id"] == release.get("release_id")
                    and isinstance(evidence_value, str) and evidence_value):
                evidence = root / evidence_value
                verified = evidence.resolve().is_relative_to(root) and evidence.is_file()
        tool["readback_verified"] = verified
        tool["delivery_status"] = (
            "verified_readback" if verified else "prepared_for_host" if read_event
            else "configured_unverified" if tool.get("configured") else "unverified"
        )
        if read_event or write_event:
            tool["coverage_status"] = "verified_callbacks"
            tool["status_reason"] = "Native callbacks captured; task completion and context use require separate evidence."
        elif (str(tool.get("coverage_status") or "").startswith("verified")
              or tool.get("coverage_status") in {"supported", "partially_supported"}):
            tool["coverage_status"] = "pending_integration"


def discover(root: Path, *, home: Path | None = None) -> dict:
    from flowmory import native_consumption, webauth

    tools = hub_service.list_tools(root, home=home)
    receipts_dir = root / RECEIPTS_DIR
    deadline = _proof_deadline()

    # Configuration receipts never override native delivery/capture coverage.
    for tool in tools:
        receipt = receipts_dir / f"{tool.get('tool_id', '')}.json"
        if not receipt.is_file():
            continue
        try:
            data = json.loads(receipt.read_text(encoding="utf-8"))
            canonical, project, files = _proof_native_files(root, data["tool_id"], data["target_path"])
            observed_hashes = _native_proof_hashes(root, canonical, project, files, deadline=deadline)
            timestamp = datetime.fromisoformat(data["bound_at"])
            valid = (
                canonical == tool.get("tool_id")
                and data.get("status") == "configured"
                and data.get("written_files") == [str(path) for path in files]
                and datetime.now(timezone.utc) - timestamp < timedelta(days=14)
                and bool(data.get("file_hashes"))
                and all(data["file_hashes"].get(str(path)) == observed_hashes[str(path)] for path in files)
            )
            tool["configured"] = valid
            tool["configuration_status"] = "configured" if valid else "invalid"
            tool["bound_receipt"] = data
        except NativeProofUnavailable as exc:
            tool['configured'] = False
            tool['configuration_status'] = 'unavailable'
            tool['configuration_reason'] = exc.reason
        except (OSError, ValueError, KeyError, TypeError):
            tool["configured"] = False
            tool["configuration_status"] = "invalid"

    _demo_delivery(root, tools)
    # Current automatic consumption is independent of historical callback,
    # restored binding and demo readback evidence.
    for tool in tools:
        tool['native_consumption'] = native_consumption.status(tool.get('tool_id', ''))

    health_path = root / "state/health.json"
    automation = {"status": "unknown", "checked_at": None}
    if health_path.is_file():
        try:
            health = json.loads(health_path.read_text(encoding="utf-8"))
            if isinstance(health, dict):
                automation = {
                    "status": health.get("status", "unknown"),
                    "checked_at": health.get("checked_at"),
                }
        except (OSError, ValueError):
            pass

    with _LOCK:
        manual = _load(root)

    workflow = _get_workflow_summary(root)

    return {
        "tools": tools,
        "manual_inputs": manual,
        "automation": automation,
        "workflow": workflow,
        "capabilities": {
            "manual_registration": True,
            "wallet_login": webauth.verifier_available(),
            "backup": True,
            "restore": True,
        },
    }


def _normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


@runtime_locked
def register(root: Path, value: str, *, home: Path | None = None) -> dict:
    """Record an identified location without binding or changing host files."""
    info = resolve_tool_input(root, value, home=home)
    if info["status"] == "unknown":
        raise ValueError("No matching local path or supported app was found; enter an absolute path")
    status = "recognized_unverified" if info["matched_tools"] else "pending_adapter"
    row = {
        "id": hashlib.sha256(info["input"].encode()).hexdigest()[:24],
        "input": info["input"], "resolved_path": info["resolved_path"],
        "matched_tools": info["matched_tools"], "kind": info["kind"],
        "management_status": status, "receipts": [],
        "detail": "Location registered; choose a supported tool and project to preview binding.",
    }
    with _LOCK:
        rows = [entry for entry in _load(root) if entry.get("id") != row["id"]]
        if len(rows) >= 128:
            raise ValueError("Manual tool registration limit reached")
        rows.append(row)
        _write_json(_state_file(root.resolve(), MANUAL_FILE), rows)
    return row


def resolve_tool_input(root: Path, value: str, *, tool_id: str | None = None,
                       home: Path | None = None) -> dict[str, Any]:
    """Read-only input classification; a folder name does not imply tool identity."""
    value = value.strip()
    if not value or len(value) > 2048 or any(ord(c) < 32 for c in value):
        raise ValueError("Enter a local path, folder name, or app name (maximum 2048 characters)")
    from flowmory.collection import _discovery_home

    discovery_home, isolated = _discovery_home(root)
    home = (discovery_home if isolated else home or discovery_home).resolve()
    if isolated and (value == "~" or value.startswith("~/")):
        entered = home / value[2:]
    else:
        entered = Path(value) if isolated else Path(value).expanduser()
    candidates = []
    if entered.is_absolute():
        candidates.append(entered)
    elif "/" in value or "\\" in value:
        raise ValueError("Use an absolute local path or a simple folder/app name")
    else:
        application_dirs = [home / "Applications"]
        if not isolated:
            application_dirs.append(Path("/Applications"))
        candidates.append(home / value)
        candidates.extend(directory / value for directory in application_dirs)
        if not value.lower().endswith(".app"):
            candidates.extend(directory / (value + ".app") for directory in application_dirs)
        if not isolated:
            executable = shutil.which(value)
            if executable:
                candidates.insert(0, Path(executable))
    if isolated:
        config = _demo_config(root)
        demo_roots = config.get("allowed_binding_roots") or [config.get("project_path")]
        allowed = [home, *(Path(path).resolve() for path in demo_roots if isinstance(path, str) and path)]
    resolved = None
    for path in candidates:
        try:
            if isolated:
                absolute = Path(os.path.abspath(path))
                if not any(absolute.is_relative_to(base) for base in allowed):
                    continue
                path = absolute.resolve()
                if not any(path.is_relative_to(base) for base in allowed):
                    continue
            if path.exists():
                resolved = path.resolve()
                break
        except (OSError, RuntimeError):
            continue
    kind = "unknown"
    if _app_path(entered) or (resolved and _app_path(resolved)):
        kind = "app"
    elif resolved and resolved.is_file():
        kind = "executable" if os.access(resolved, os.X_OK) else "config"
    elif resolved and resolved.is_dir():
        kind = "project"
    matched = []
    registry = ToolRegistry.load(root)
    # Existing ordinary project/config paths cannot select an adapter by basename.
    if kind not in {"project", "config"}:
        exact = registry.resolve(value)
        labels = {_normalized(value), _normalized(entered.stem), _normalized(entered.name)}
        for definition in registry.all():
            if exact is not None and definition.tool_id != exact.tool_id:
                continue
            names = {definition.tool_id, definition.display_name, *definition.aliases, *definition.host_commands}
            names.update(Path(path).stem for path in definition.host_app_paths)
            if labels & {_normalized(name) for name in names}:
                matched.append(definition.tool_id)
    if tool_id:
        definition = registry.resolve(tool_id)
        if definition is None:
            raise ValueError(f"Unknown tool_id: {tool_id}")
        if definition.tool_id not in matched:
            matched.append(definition.tool_id)
    reason = None
    can_write = False
    if kind == "project":
        can_write = True
        reason = "Project directory ready for Preview/Apply dual-action binding (requires confirmation)"
    elif kind == "app":
        reason = "Cannot write configuration inside application bundle; choose a project directory"
    else:
        reason = "Choose an explicit existing project directory; apps and executables are discovery clues only"
    return {
        "location_id": hashlib.sha256(value.encode()).hexdigest()[:16],
        "input": value, "resolved_path": str(resolved) if resolved else None,
        "kind": kind, "can_write_config": can_write, "matched_tools": matched,
        "reason": reason, "status": "recognized" if (matched or resolved) else "unknown",
    }


resolve_tool_location = resolve_tool_input


_TRUST_GATED_TOOLS = {
    "codex": "请在下次打开 Codex 时在原生弹窗中点击 Allow Hook 即生效。",
    "codex-app": "请在 Codex App 信任此项目，并审核、允许此项目的 Flowmory 只读 Hook。",
    "minimax": "请在 MiniMax 桌面端授权访问 Flowmory 只读目录。",
    "antigravity": "请在 Antigravity 中允许 PreInvocation 只读 Hook。",
}

_HOOK_CLI_TOOLS = {
    "claude-code": (".claude/settings.json", "SessionStart"),
    "codex": (".codex/hooks.json", "UserPromptSubmit"),
    "antigravity": (".gemini/config/hooks.json", "PreInvocation"),
}
_CODEX_APP_HOOK = ".codex/hooks.json"


def readonly_context_command(root: Path, pid: str, project: Path) -> str:
    source = str(Path(__file__).resolve().parent.parent)
    entry = "import sys; sys.path.insert(0, sys.argv.pop(1)); from flowmory.cli import app; app()"
    return shlex.join([
        sys.executable, "-I", "-c", entry, source, "unified-read", str(root),
        "--project-id", pid, "--project-path", str(project),
    ])


def _readonly_pointer_block(root: Path, pid: str, project: Path) -> str:
    command = readonly_context_command(root, pid, project)
    return (
        f"<!-- FLOWMORY:START -->\n"
        "# Flowmory Read-Only Context\n"
        "Read the current authorized workflow and memory for this project with this command. "
        "If the command blocks or is unavailable, continue using the host's native context.\n"
        f"`{command}`\n"
        f"<!-- FLOWMORY:END -->"
    )


def _binding_authority(root: Path, project: str, pid: str) -> dict[str, Any]:
    from flowmory import collection, memory_federation, project_id
    from flowmory.user_scope import ensure_user_scope

    if project_id.active_workspace_bindings(root).get(project) != pid:
        raise ValueError("Authorize collection for this workspace before configuring the tool")
    if pid in memory_federation._load_withdrawn_state(root)[2]:
        raise ValueError("Workspace authorization is paused")
    return {
        "owner": ensure_user_scope(root, create=False),
        "release": _file_hash(_state_file(root, memory_federation.RELEASE_PATH)),
        "withdrawals": _file_hash(_state_file(root, memory_federation.WITHDRAWN_LEDGER_PATH)),
        "capture_policy": _file_hash(_state_file(root, memory_federation.NATIVE_CAPTURE_PATH)),
        "collection_inputs": collection._inputs_digest(root, collection._config(root)),
    }


def _merge_readonly_hook_json(target: Path, *, root: Path, tool_id: str, event_name: str, home: Path) -> str:
    from flowmory.harvest import runtime_paths
    existing: dict[str, Any] = {}
    if target.is_file():
        loaded = json.loads(_owned_json_bytes(target, 2 * 1024 * 1024))
        if not isinstance(loaded, dict) or not isinstance(loaded.get("hooks", {}), dict):
            raise ValueError("Existing Hook configuration must be a JSON object with a hooks object")
        existing = loaded
    paths = runtime_paths(root, home=home)
    py_bin = paths.app_venv / "bin" / "python"
    if not py_bin.exists():
        py_bin = Path(__import__("sys").executable)
    root_arg = shlex.quote(str(root.resolve()))
    cmd = (
        f'[ "${{FLOWMORY_ANALYSIS_JOB:-0}}" = 1 ] || '
        f'FLOWMORY_ROOT={root_arg} '
        f'{shlex.quote(str(py_bin))} -I -m adapters.hooks.readonly_brief_hook '
        f'--root {root_arg} --tool {tool_id} --phase '
    )

    def entry(phase: str) -> dict:
        return {"matcher": "", "hooks": [{"type": "command", "command": cmd + phase, "timeout": 1}]}

    hooks_obj = dict(existing.get("hooks", {}))
    # Never remove a hand-written hook merely because it mentions Flowmory.
    phases = ("SessionStart", "UserPromptSubmit") if tool_id == "claude-code" else (event_name,)
    for phase in phases:
        if phase not in hooks_obj:
            continue
        if not isinstance(hooks_obj[phase], list):
            raise ValueError(f"Existing {phase} hooks must be an array")
        ours = entry(phase)
        hooks_obj[phase] = [group for group in hooks_obj[phase] if group != ours]
    hooks_obj.setdefault(event_name, []).append(entry(event_name))
    merged = {**existing, "hooks": hooks_obj}
    return json.dumps(merged, ensure_ascii=False, indent=2) + "\n"


@runtime_locked
def plan_tool_binding(root: Path, tool_id: str, location_id: str = "", *,
                      project_path: Path | None = None, home: Path | None = None,
                      per_prompt: bool = False,
                      restore_job_id: str | None = None,
                      source_project_id: str | None = None,
                      session_key: str | None = None) -> dict[str, Any]:
    """Preview a read-only host entry for an already authorized workspace."""
    from flowmory import project_id as pid_mod
    from flowmory.project_sync import _project_directory_identity, _require_project_identity
    from flowmory.user_scope import ensure_user_scope

    root = root.resolve()
    ensure_user_scope(root, create=False)
    project = _safe_project(root, project_path, writable=False)
    definition = ToolRegistry.load(root).resolve(tool_id)
    if definition is None or not definition.enabled or definition.tool_id not in _PROJECT_RULES:
        raise ValueError(f"Unsupported or disabled tool for binding: {tool_id}")
    canonical = definition.tool_id
    if type(per_prompt) is not bool or (per_prompt and canonical != "claude-code"):
        raise ValueError("Only Claude Code offers a choice of prompt or startup delivery")
    demo_cfg = _demo_config(root)
    effective_home = (home or Path(demo_cfg.get("home") or Path.home())).expanduser().resolve()

    project = _safe_project(root, pid_mod.resolve_project_root(project), writable=canonical not in _HOOK_CLI_TOOLS)
    target_project_str = str(project)

    map_path = _state_file(root, Path("state/project-map.json"))
    approved_map_path = _state_file(root, Path("state/approved-project-map.json"))
    restore_receipt_hash = None
    if restore_job_id or source_project_id:
        if not restore_job_id or not source_project_id:
            raise ValueError("restore_job_id and source_project_id must be selected together")
        receipt_path, _receipt = _restore_binding_receipt(root, restore_job_id)
        restore_receipt_hash = _file_hash(receipt_path)
        _restore_source_mapping(root, restore_job_id, source_project_id)
    target_pid = source_project_id if restore_job_id else pid_mod.active_workspace_bindings(root).get(target_project_str)
    if not target_pid:
        raise ValueError("Authorize collection for this workspace before configuring the tool")
    authority = _binding_authority(root, target_project_str, target_pid)

    if canonical == "codex-app":
        host_root = project
        target = host_root / _CODEX_APP_HOOK
        hook_tool, event_name = "codex", "UserPromptSubmit"
    elif canonical in _HOOK_CLI_TOOLS:
        rel_hook, event_name = _HOOK_CLI_TOOLS[canonical]
        if per_prompt:
            event_name = "UserPromptSubmit"
        host_root = effective_home
        target = host_root / rel_hook
        hook_tool = canonical
    else:
        host_root = project
        target = host_root / _PROJECT_RULES[canonical][0]
        hook_tool = None
    _safe_file(host_root, target)
    project_identity = _project_directory_identity(project)
    host_identity = _project_directory_identity(host_root)
    parent_identity = _project_directory_identity(target.parent) if target.parent.is_dir() else None
    before_hash = _file_hash(target)
    if hook_tool:
        contents = _merge_readonly_hook_json(
            target, root=root, tool_id=hook_tool, event_name=event_name, home=effective_home,
        )
    else:
        block = _readonly_pointer_block(root, target_pid, project)
        if canonical == "cursor" and target.suffix == ".mdc":
            block = (
                "---\ndescription: Flowmory read-only context pointer\n"
                "globs:\nalwaysApply: true\n---\n\n" + block
            )
        contents = _planned_content(target, block, cursor=(canonical == "cursor"))
    if _file_hash(target) != before_hash:
        raise ValueError("Host configuration changed during preview. Preview again.")
    _require_project_identity(project, project_identity)
    _require_project_identity(host_root, host_identity)
    if parent_identity is not None:
        _require_project_identity(target.parent, parent_identity)
    elif target.parent.exists():
        raise ValueError("Host configuration directory changed during preview. Preview again.")

    planned_files = {str(target): contents}
    files_to_write = list(planned_files)
    backups_to_create = [f"{p}.before" for p in files_to_write if Path(p).exists() and not Path(f"{p}.before").exists()]
    requires_trust = canonical in _TRUST_GATED_TOOLS
    brief_path = str(root / "wiki" / "read" / "briefs" / f"{target_pid}.md")

    plan_payload: dict[str, Any] = {
        "schema_version": 2,
        "status": "installation_planned",
        "authority": authority,
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        "session_key": session_key,
        "nonce": secrets.token_hex(16),
        "root": str(root),
        "tool_id": canonical,
        "location_id": location_id,
        "project_path": target_project_str,
        "target_project_path": target_project_str,
        "project_identity": project_identity,
        "host_identity": host_identity,
        "file_parent_identities": {str(target): parent_identity},
        "source_project_id": target_pid,
        "files_to_write": files_to_write,
        "planned_contents": planned_files,
        "file_before_hashes": {str(target): before_hash},
        "backups_to_create": backups_to_create,
        "brief_path": brief_path,
        "requires_host_trust": requires_trust,
        "host_trust_hint": _TRUST_GATED_TOOLS.get(canonical, ""),
        "restore_job_id": restore_job_id,
        "restore_receipt_sha256": restore_receipt_hash,
        "project_map_before_hash": _file_hash(map_path),
        "approved_project_map_before_hash": _file_hash(approved_map_path),
    }
    plan_hash = hashlib.sha256(json.dumps(plan_payload, sort_keys=True).encode()).hexdigest()
    plan_record = {**plan_payload, "plan_id": plan_hash[:16], "plan_hash": plan_hash}
    _write_json(_state_file(root, PLANS_DIR / f"{plan_hash}.json"), plan_record)
    return {
        "plan_id": plan_hash[:16],
        "plan_hash": plan_hash,
        "tool_id": canonical,
        "project_id": target_pid,
        "project_path": target_project_str,
        "action_b": {"files_to_write": files_to_write, "backups_to_create": backups_to_create,
                     "event": event_name if hook_tool else None},
        "requires_host_trust": requires_trust,
        "host_trust_hint": _TRUST_GATED_TOOLS.get(canonical, ""),
        "status": "installation_planned",
    }


@runtime_locked
def apply_tool_binding(root: Path, plan_hash: str, plan_data: dict[str, Any] | None = None, *,
                       home: Path | None = None, session_key: str | None = None) -> dict[str, Any]:
    """Apply a current host-only plan with a .before backup."""
    from flowmory import project_id as pid_mod
    from flowmory.project_sync import (
        _project_directory_identity, _read_confirmed_target, _require_project_identity,
        _rollback_writes, _write_single_target,
    )
    from flowmory.publication import _write_bytes

    root = root.resolve()
    if not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash):
        raise ValueError("Invalid plan_hash")
    plan_path = _state_file(root, PLANS_DIR / f"{plan_hash}.json")
    if not plan_path.is_file() or plan_path.is_symlink():
        raise ValueError("Tool binding plan not found")
    plan = json.loads(_owned_json_bytes(plan_path, 2 * 1024 * 1024))
    if not isinstance(plan, dict) or plan.get("plan_hash") != plan_hash:
        raise ValueError("Invalid tool binding plan")
    if plan.get("status") != "installation_planned":
        raise ValueError(f"Tool binding plan is not pending (status={plan.get('status')})")
    if (plan.get("schema_version") != 2 or plan.get("session_key") != session_key
            or datetime.now(timezone.utc) >= datetime.fromisoformat(plan["expires_at"])):
        raise ValueError("Tool binding preview expired or belongs to a different session. Preview again.")

    payload_check = {k: v for k, v in plan.items() if k not in {"plan_hash", "plan_id"}}
    expected_hash = hashlib.sha256(json.dumps(payload_check, sort_keys=True).encode()).hexdigest()
    if expected_hash != plan_hash or plan.get("root") != str(root):
        raise ValueError("Tool binding plan integrity check failed")

    canonical = plan["tool_id"]
    project = _safe_project(root, Path(plan["target_project_path"]), writable=canonical not in _HOOK_CLI_TOOLS)
    _restore_binding_context(root, plan, project)

    target_pid = plan["source_project_id"]
    target_project_str = plan["target_project_path"]
    if (str(pid_mod.resolve_project_root(project)) != target_project_str
            or _binding_authority(root, target_project_str, target_pid) != plan.get("authority")):
        raise ValueError("Workspace authorization or the published release changed. Preview again.")

    # Recheck host paths before any mappings or host files change. The host
    # configuration may have been replaced since the preview was created.
    if canonical in _HOOK_CLI_TOOLS:
        demo_cfg = _demo_config(root)
        host_root = (home or Path(demo_cfg.get("home") or Path.home())).expanduser().resolve()
    else:
        host_root = project
    parent_identities = plan.get("file_parent_identities")
    if not isinstance(parent_identities, dict) or set(parent_identities) != set(plan["files_to_write"]):
        raise ValueError("Tool binding preview needs directory identities. Preview again.")
    parent_identities = dict(parent_identities)

    def verify_directories() -> None:
        _require_project_identity(project, plan.get("project_identity"))
        _require_project_identity(host_root, plan.get("host_identity"))
        for path_str, expected in parent_identities.items():
            if expected is not None:
                _require_project_identity(Path(path_str).parent, expected)

    for path_str in plan.get("files_to_write") or []:
        path = Path(path_str)
        _safe_file(host_root, path)
        if parent_identities[path_str] is None and path.parent.exists():
            raise ValueError("Host configuration directory changed after preview. Preview again.")
        if "file_before_hashes" in plan and _file_hash(path) != plan["file_before_hashes"].get(path_str):
            raise ValueError("Host configuration changed after preview. Preview again before applying.")
    verify_directories()

    written_files: list[str] = []
    file_hashes: dict[str, str] = {}
    backup_paths: dict[str, str] = {}
    planned_contents = plan.get("planned_contents") or {}
    rollback_records = []
    try:
        for path_str in plan["files_to_write"]:
            target = Path(path_str)
            body = planned_contents[path_str].encode("utf-8")
            verify_directories()
            original = _read_confirmed_target(target, plan["file_before_hashes"][path_str])
            target.parent.mkdir(parents=True, exist_ok=True)
            if parent_identities[path_str] is None:
                parent_identities[path_str] = _project_directory_identity(target.parent)
            verify_directories()
            before_path = Path(f"{path_str}.before")
            if before_path.is_symlink() or (before_path.exists() and not before_path.is_file()):
                raise ValueError(f"Backup path must be a regular file: {before_path.name}")
            if original is not None and not before_path.exists():
                verify_directories()
                _write_bytes(host_root, before_path.relative_to(host_root), original, immutable=True)
                backup_paths[path_str] = str(before_path)
            if original != body:
                _write_single_target(target, body, existed=original is not None, expected_original_bytes=original,
                                     new_mode=0o600, verify_project=verify_directories)
                rollback_records.append((target, original, body))
            written_files.append(path_str)
            file_hashes[path_str] = hashlib.sha256(body).hexdigest()
        requires_trust = bool(plan.get("requires_host_trust"))
        receipt = {
            "schema_version": 1,
            "tool_id": canonical,
            "status": "awaiting_host_trust" if requires_trust else "configured",
            "bound_at": _now_iso(),
            "target_path": target_project_str,
            "target_project_path": target_project_str,
            "source_project_id": target_pid,
            "written_files": written_files,
            "file_hashes": file_hashes,
            "backup_paths": backup_paths,
            "brief_path": plan["brief_path"],
            "plan_hash": plan_hash,
            "restore_job_id": plan.get("restore_job_id"),
            "activation_receipt_sha256": plan.get("restore_receipt_sha256"),
            "requires_host_trust": requires_trust,
            "host_trust_hint": plan.get("host_trust_hint", ""),
        }
        applied_plan = {**plan, "status": "applied", "applied_at": receipt["bound_at"]}
        _write_json(plan_path, applied_plan)
        _write_json(_state_file(root, RECEIPTS_DIR / f"{canonical}.json"), receipt)
    except Exception:
        if _rollback_writes(rollback_records, verify_project=verify_directories):
            raise RuntimeError("Host configuration rollback could not be confirmed")
        raise
    return receipt


def workflow_status(root: Path, *, project_id: str | None = None) -> dict[str, Any]:
    return _get_workflow_summary(root, project_id=project_id)
