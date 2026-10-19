"""Bounded local discovery and operator-supplied tool locations with real adapter binding.

Registration and discovery connect to concrete adapter bindings, generating verifiable receipts:
- Supported tools write only explicit, validated project rules through stored plans.
- App and executable locations are discovery clues, never write targets.
- Unknown tools are safely recorded with 'pending_adapter' status.
- Bounded workflow status exposes active projects, recent work results, and risks to Entry 1.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flowmory import hub_service
from flowmory.runtime_lock import runtime_locked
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
    from flowmory.project_id import load_project_map, resolve_project_id
    root = root.resolve()
    mapping = load_project_map(root)
    demo = _demo_config(root)
    selected_path = demo.get("project_path")
    if project_id:
        selected_path = next((path for path, identity in mapping.items() if identity == project_id), None)
    elif selected_path:
        selected_path = str(Path(selected_path).resolve())
    else:
        selected_path = next(iter(mapping), str(root))
    selected_id = project_id or mapping.get(selected_path or "")
    if not selected_id and selected_path:
        try:
            safe = _safe_project(root, Path(selected_path))
            selected_id = resolve_project_id(safe).project_id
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


def _safe_project(root: Path, project: Path | None) -> Path:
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
    if not os.access(resolved, os.W_OK | os.X_OK):
        raise ValueError("Project directory is not writable")
    return resolved


def _safe_file(project: Path, path: Path) -> None:
    if not path.resolve().is_relative_to(project):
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
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        raise ValueError(f"Configuration directory is not writable: {parent}")
    if path.exists() and not os.access(path, os.W_OK):
        raise ValueError(f"Configuration file is not writable: {path}")


def _state_file(root: Path, relative: Path) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise ValueError("Binding state path escapes the data root")
    current = path
    while current != root:
        if current.is_symlink():
            raise ValueError("Binding state path cannot be a symlink")
        current = current.parent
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
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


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


def _restore_binding_receipt(root: Path, restore_job_id: str) -> tuple[Path, dict[str, Any]]:
    """Read durable local activation evidence for an approved restored snapshot."""
    if not isinstance(restore_job_id, str) or not re.fullmatch(r"rst_[0-9a-f]{16}", restore_job_id):
        raise ValueError("Invalid restore_job_id")
    journal = root / ".restore-transaction.json"
    if journal.exists() or journal.is_symlink():
        raise ValueError("Restore transaction is pending; recover before binding a project")
    receipt_path = root / ".restore-transactions" / restore_job_id / "activation.json"
    _safe_file(root, receipt_path)
    if not receipt_path.is_file() or receipt_path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("A matching approved activation receipt is required")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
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


@runtime_locked
def validated_restored_binding(root: Path, tool_id: str, restore_job_id: str) -> dict[str, Any]:
    """Return a still-valid human-applied binding for one activated snapshot."""
    root = root.resolve()
    definition = ToolRegistry.load(root).resolve(tool_id)
    if definition is None or not definition.enabled:
        raise ValueError("Unknown or disabled tool binding")
    canonical = definition.tool_id
    receipt_path = _state_file(root, RECEIPTS_DIR / f"{canonical}.json")
    if receipt_path.is_symlink() or not receipt_path.is_file() or receipt_path.stat().st_size > 1024 * 1024:
        raise ValueError("A matching applied tool binding is required")
    try:
        binding = json.loads(receipt_path.read_text(encoding="utf-8"))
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
    project = _safe_project(root, Path(target_path))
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
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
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

    _expected_tool, expected_files = _binding_files(root, canonical, project)
    expected_paths = [str(path) for path in expected_files]
    file_hashes = binding.get("file_hashes")
    if (binding.get("written_files") != expected_paths or not isinstance(file_hashes, dict)
            or set(file_hashes) != set(expected_paths)
            or plan.get("files_to_write") != expected_paths):
        raise ValueError("Bound tool configuration files changed")
    for path in expected_files:
        _safe_file(project, path)
        if not isinstance(file_hashes.get(str(path)), str) or _file_hash(path) != file_hashes[str(path)]:
            raise ValueError("Bound tool configuration changed after approval")
    if _file_hash(map_path) is None or _file_hash(approved_map_path) is None:
        raise ValueError("Approved restored project mapping is missing")
    return binding


@runtime_locked
def restored_event_authorized(
    root: Path, project: dict[str, str] | None, event_path: Path,
) -> bool:
    """Authorize old-path history only when the activated snapshot still proves it."""
    root = root.resolve()
    event_path = Path(event_path)
    if (event_path.is_symlink() or not event_path.is_file()
            or event_path.resolve() != event_path or not event_path.is_relative_to(root)):
        return False
    relative = event_path.relative_to(root).as_posix()
    if not re.fullmatch(r"raw/events/(?:inbox|processed)/.+\.json", relative):
        return False
    try:
        event = json.loads(event_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(event, dict) or event.get("project_id") is None:
        return False

    from flowmory.user_scope import ensure_user_scope

    # The activated snapshot is the provenance bridge across machines. Its
    # archived owner may differ; the current root itself remains user-scoped.
    ensure_user_scope(root, create=False)
    directory = _state_file(root, RECEIPTS_DIR)
    if directory.is_symlink() or not directory.is_dir():
        return False
    for receipt_path in sorted(directory.glob("*.json")):
        if receipt_path.is_symlink() or receipt_path.stat().st_size > 1024 * 1024:
            continue
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            job_id = receipt.get("restore_job_id") if isinstance(receipt, dict) else None
            tool_id = receipt.get("tool_id") if isinstance(receipt, dict) else None
            if not isinstance(job_id, str) or not isinstance(tool_id, str):
                continue
            validated = validated_restored_binding(root, tool_id, job_id)
            if ((project is not None and (
                    validated.get("target_path") != project.get("path")
                    or validated.get("source_project_id") != project.get("id")))
                    or event.get("project_id") != validated.get("source_project_id")):
                continue
            _activation_path, activation = _restore_binding_receipt(root, job_id)
            expected = activation.get("manifest", {}).get("file_hashes", {}).get(relative)
            if isinstance(expected, str) and expected == _file_hash(event_path):
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def _restore_source_mapping(root: Path, source_project_id: str) -> tuple[Path, dict[str, str]]:
    if (not isinstance(source_project_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", source_project_id)):
        raise ValueError("Invalid source_project_id")
    from flowmory import project_id

    map_path = _state_file(root, Path("state/project-map.json"))
    mapping = project_id.load_project_map(root)
    if source_project_id not in mapping.values():
        raise ValueError("Source project is not present in the restored project map")
    return map_path, mapping


@runtime_locked
def restore_project_sources(root: Path, restore_job_id: str) -> dict[str, Any]:
    """List only project identities from a locally approved restore receipt."""
    _restore_binding_receipt(root.resolve(), restore_job_id)
    from flowmory import project_id

    labels: dict[str, str] = {}
    for source_path, identity in project_id.load_project_map(root).items():
        labels.setdefault(identity, Path(source_path).name or identity)
    projects = [
        {"project_id": identity, "label": labels[identity]}
        for identity in sorted(labels)
    ]
    return {"restore_job_id": restore_job_id, "projects": projects}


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
    if not restore_job_id and not source_project_id:
        return Path(), None, Path(), None
    if not restore_job_id or not source_project_id:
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
    _map_path, _mapping = _restore_source_mapping(root, source_project_id)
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
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    start, end = adapters.MARKER_START, adapters.MARKER_END
    section = block.rstrip()
    if cursor and path.suffix != ".mdc":
        start, end = "<!-- FLOWMORY:CURSOR:START -->", "<!-- FLOWMORY:CURSOR:END -->"
        section = f"{start}\n{section}\n{end}"
    elif adapters.SHELL_MARKER_START in existing and start not in existing:
        start, end = adapters.SHELL_MARKER_START, adapters.SHELL_MARKER_END
    if (start in existing) != (end in existing):
        raise ValueError(f"Incomplete managed configuration block: {path}")
    if start in existing and end in existing:
        before = existing.split(start, 1)[0].rstrip()
        after = existing.split(end, 1)[1].lstrip().rstrip()
        content = "\n\n".join(part for part in (before, section, after) if part)
    elif existing.strip():
        content = existing.rstrip() + "\n\n" + section
    else:
        content = section
    return content + "\n"


def bind_tool(root: Path, tool_id: str, *, target_path: Path | None = None,
              home: Path | None = None) -> dict[str, Any]:
    """Compatibility entry point using the same validated service plan."""
    plan = plan_tool_binding(root, tool_id, project_path=target_path, home=home)
    return apply_tool_binding(root, plan["plan_hash"], home=home)


def rebind_all(root: Path, *, home: Path | None = None) -> list[str]:
    """Rebind all configured or manually registered tools to root after a restore."""
    root = root.resolve()
    bound: list[str] = []
    # 1. Re-bind manually registered tools
    with _LOCK:
        manual_rows = _load(root)
    for row in manual_rows:
        resolved_p = Path(row["resolved_path"]) if row.get("resolved_path") else None
        for t in row.get("matched_tools", []):
            try:
                bind_tool(root, t, target_path=resolved_p, home=home)
                bound.append(t)
            except Exception:
                pass

    # 2. Re-bind any existing tool receipts
    receipts_dir = root / RECEIPTS_DIR
    if receipts_dir.is_dir():
        for r_file in receipts_dir.glob("*.json"):
            tool_id = r_file.stem
            if tool_id not in bound:
                target_p = None
                try:
                    r_data = json.loads(r_file.read_text(encoding="utf-8"))
                    if isinstance(r_data, dict) and r_data.get("target_path"):
                        target_p = Path(r_data["target_path"])
                except Exception:
                    target_p = None
                try:
                    bind_tool(root, tool_id, target_path=target_p, home=home)
                    bound.append(tool_id)
                except Exception:
                    pass
    return sorted(list(set(bound)))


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
    from flowmory import webauth

    tools = hub_service.list_tools(root, home=home)
    receipts_dir = root / RECEIPTS_DIR

    # Configuration receipts never override native delivery/capture coverage.
    for tool in tools:
        receipt = receipts_dir / f"{tool.get('tool_id', '')}.json"
        if not receipt.is_file():
            continue
        try:
            data = json.loads(receipt.read_text(encoding="utf-8"))
            project = _safe_project(root, Path(data["target_path"]))
            canonical, files = _binding_files(root, data["tool_id"], project)
            timestamp = datetime.fromisoformat(data["bound_at"])
            valid = (
                canonical == tool.get("tool_id")
                and data.get("status") == "configured"
                and data.get("written_files") == [str(path) for path in files]
                and datetime.now(timezone.utc) - timestamp < timedelta(days=14)
                and bool(data.get("file_hashes"))
                and all(data["file_hashes"].get(str(path)) == _file_hash(path)
                        and path.is_file() for path in files)
            )
            tool["configured"] = valid
            tool["configuration_status"] = "configured" if valid else "invalid"
            tool["bound_receipt"] = data
        except (OSError, ValueError, KeyError, TypeError):
            tool["configured"] = False
            tool["configuration_status"] = "invalid"

    _demo_delivery(root, tools)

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
    config = _demo_config(root)
    home = (home or Path(config.get("home") or Path.home())).resolve()
    entered = Path(value).expanduser()
    candidates = []
    if entered.is_absolute():
        candidates.append(entered)
    elif "/" in value or "\\" in value:
        raise ValueError("Use an absolute local path or a simple folder/app name")
    else:
        candidates.extend([home / value, home / "Applications" / value, Path("/Applications") / value])
        if not value.lower().endswith(".app"):
            candidates.extend([home / "Applications" / (value + ".app"), Path("/Applications") / (value + ".app")])
        executable = shutil.which(value)
        if executable:
            candidates.insert(0, Path(executable))
    resolved = next((path.resolve() for path in candidates if path.exists()), None)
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
        try:
            _safe_project(root, resolved)
            can_write = True
        except ValueError as exc:
            reason = str(exc)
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


@runtime_locked
def plan_tool_binding(root: Path, tool_id: str, location_id: str = "", *,
                      project_path: Path | None = None, home: Path | None = None,
                      restore_job_id: str | None = None,
                      source_project_id: str | None = None) -> dict[str, Any]:
    """Persist an expiring plan whose exact write set and file versions are server-owned."""
    root = root.resolve()
    project = _safe_project(root, project_path)
    canonical, files = _binding_files(root, tool_id, project)
    from flowmory import adapters
    restore_fields = (restore_job_id is not None, source_project_id is not None)
    if any(restore_fields) and not all(restore_fields):
        raise ValueError("restore_job_id and source_project_id must be selected together")
    restore_receipt_path = None
    restore_receipt_hash = None
    map_path = None
    map_hash = None
    target_identity_path = None
    previous_project_id = None
    approved_map_path = None
    approved_map_hash = None
    if restore_job_id and source_project_id:
        restore_receipt_path, _receipt = _restore_binding_receipt(root, restore_job_id)
        map_path, mapping = _restore_source_mapping(root, source_project_id)
        from flowmory import project_id

        target_identity_path = str(project_id.resolve_project_root(project))
        restore_receipt_hash = _file_hash(restore_receipt_path)
        map_hash = _file_hash(map_path)
        approved_map_path = _state_file(root, Path("state/approved-project-map.json"))
        approved_map_hash = _file_hash(approved_map_path)
        previous_project_id = mapping.get(target_identity_path)
    with _LOCK:
        if len(_load(root)) >= 128:
            raise ValueError("Manual tool registration limit reached")
        block = adapters._context_block(root, tool=canonical, project=project)
        changes = [{"path": str(path), "action": "update" if path.exists() else "create",
                    "before": path.read_text(encoding="utf-8") if path.exists() else "",
                    "after": _planned_content(path, block, cursor=canonical == "cursor")}
                   for path in files]
        plan = {
            "root": str(root), "tool_id": canonical, "location_id": location_id,
            "project_path": str(project), "files_to_write": [str(path) for path in files],
            "before_hashes": {str(path): _file_hash(path) for path in files},
            "changes": changes,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            "nonce": secrets.token_hex(16), "status": "installation_planned",
        }
        if restore_job_id and source_project_id:
            plan.update(
                restore_job_id=restore_job_id,
                source_project_id=source_project_id,
                target_project_path=target_identity_path,
                target_project_previous_id=previous_project_id,
                restore_receipt_sha256=restore_receipt_hash,
                project_map_before_hash=map_hash,
                approved_project_map_before_hash=approved_map_hash,
            )
        digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        plan.update(plan_hash=digest, plan_id=digest)
        _write_json(_state_file(root, PLANS_DIR / f"{digest}.json"), plan)
    return plan


@runtime_locked
def apply_tool_binding(root: Path, plan_hash: str, plan_data: dict[str, Any] | None = None, *,
                       home: Path | None = None) -> dict[str, Any]:
    """Apply only a stored plan after rechecking scope, expiry and original file hashes."""
    root = root.resolve()
    if not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash):
        raise ValueError("Plan hash mismatch or plan has expired")
    with _LOCK:
        plan_path = _state_file(root, PLANS_DIR / f"{plan_hash}.json")
        if not plan_path.is_file():
            raise ValueError("Plan hash mismatch or plan has expired")
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        if plan.get("root") != str(root) or plan.get("status") != "installation_planned":
            raise ValueError("Plan root mismatch or plan already applied")
        if datetime.fromisoformat(plan["expires_at"]) <= datetime.now(timezone.utc):
            raise ValueError("Binding plan has expired")
        stored_digest = hashlib.sha256(json.dumps(
            {key: value for key, value in plan.items() if key not in {"plan_hash", "plan_id"}},
            sort_keys=True,
        ).encode()).hexdigest()
        if stored_digest != plan_hash:
            raise ValueError("Stored binding plan hash mismatch; create a new plan")
        if plan_data is not None and any(plan_data.get(key) != plan.get(key)
                                        for key in ("tool_id", "project_path", "files_to_write",
                                                    "location_id", "restore_job_id", "source_project_id",
                                                    "target_project_path")):
            raise ValueError("Client binding plan does not match the server plan")
        project = _safe_project(root, Path(plan["project_path"]))
        map_path, map_original, approved_map_path, approved_map_original = _restore_binding_context(
            root, plan, project,
        )
        canonical, files = _binding_files(root, plan["tool_id"], project)
        if [str(path) for path in files] != plan["files_to_write"]:
            raise ValueError("Binding actions changed; create a new plan")
        if len(_load(root)) >= 128:
            raise ValueError("Manual tool registration limit reached")
        if any(_file_hash(path) != plan["before_hashes"].get(str(path)) for path in files):
            raise ValueError("Configuration changed after preview; create a new plan")
        receipt_path = _state_file(root, RECEIPTS_DIR / f"{canonical}.json")
        receipt_original = receipt_path.read_bytes() if receipt_path.is_file() else None
        plan_original = plan_path.read_bytes()
        originals = {path: path.read_bytes() if path.exists() else None for path in files}
        written_hashes: dict[Path, str | None] = {}
        map_written_hash = None
        map_original_hash = _file_hash(map_path) if plan.get("restore_job_id") else None
        approved_map_written_hash = None
        approved_map_original_hash = _file_hash(approved_map_path) if plan.get("restore_job_id") else None
        try:
            for path in files:
                _safe_file(project, path)
                if _file_hash(path) != plan["before_hashes"].get(str(path)):
                    raise ValueError(f"Configuration changed during binding: {path}")
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    content = plan["changes"][files.index(path)]["after"]
                    path.write_text(content, encoding="utf-8")
                    if _file_hash(path) != hashlib.sha256(content.encode()).hexdigest():
                        raise ValueError(f"Configuration readback failed: {path}")
                finally:
                    written_hashes[path] = _file_hash(path)
            if plan.get("restore_job_id"):
                from flowmory import project_id

                mapping = project_id.load_project_map(root)
                mapping[plan["target_project_path"]] = plan["source_project_id"]
                map_written_hash = hashlib.sha256(json.dumps(
                    dict(sorted(mapping.items())), ensure_ascii=False, indent=2
                ).encode("utf-8")).hexdigest()
                project_id.save_project_map(root, mapping)
                if _file_hash(map_path) != map_written_hash:
                    raise ValueError("Restored project mapping readback failed")
                approved_mapping = project_id.load_approved_project_map(root)
                approved_mapping[plan["target_project_path"]] = plan["source_project_id"]
                approved_map_written_hash = hashlib.sha256(json.dumps(
                    dict(sorted(approved_mapping.items())), ensure_ascii=False, indent=2
                ).encode("utf-8")).hexdigest()
                project_id.save_approved_project_map(root, approved_mapping)
                if _file_hash(approved_map_path) != approved_map_written_hash:
                    raise ValueError("Approved project mapping readback failed")
            receipt = {
                "tool_id": canonical, "bound_at": _now_iso(), "target_path": str(project),
                "written_files": [str(path) for path in files],
                "file_hashes": {str(path): _file_hash(path) for path in files},
                "status": "configured", "verified": False,
                "verification_scope": "configuration_files_only", "plan_hash": plan_hash,
            }
            if plan.get("restore_job_id"):
                receipt.update(
                    restore_job_id=plan["restore_job_id"],
                    source_project_id=plan["source_project_id"],
                    target_project_path=plan["target_project_path"],
                    location_id=plan["location_id"],
                    activation_receipt_sha256=plan["restore_receipt_sha256"],
                )
            _write_json(receipt_path, receipt)
            plan["status"] = "applied"
            _write_json(plan_path, plan)
        except Exception as exc:
            residual = []
            if map_written_hash is not None:
                try:
                    current_map_hash = _file_hash(map_path)
                    if current_map_hash == map_original_hash:
                        pass
                    elif current_map_hash != map_written_hash:
                        residual.append(str(map_path))
                    elif map_original is None:
                        map_path.unlink(missing_ok=True)
                    else:
                        map_path.write_bytes(map_original)
                except OSError:
                    residual.append(str(map_path))
            if approved_map_written_hash is not None:
                try:
                    current_hash = _file_hash(approved_map_path)
                    if current_hash == approved_map_original_hash:
                        pass
                    elif current_hash != approved_map_written_hash:
                        residual.append(str(approved_map_path))
                    elif approved_map_original is None:
                        approved_map_path.unlink(missing_ok=True)
                    else:
                        approved_map_path.write_bytes(approved_map_original)
                except OSError:
                    residual.append(str(approved_map_path))
            try:
                if receipt_original is None:
                    receipt_path.unlink(missing_ok=True)
                elif not receipt_path.is_symlink():
                    receipt_path.write_bytes(receipt_original)
            except OSError:
                residual.append(str(receipt_path))
            try:
                if not plan_path.is_symlink():
                    plan_path.write_bytes(plan_original)
            except OSError:
                residual.append(str(plan_path))
            for path, expected in written_hashes.items():
                try:
                    _safe_file(project, path)
                    if _file_hash(path) != expected:
                        residual.append(str(path))
                    elif originals[path] is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(originals[path])
                except (OSError, ValueError):
                    residual.append(str(path))
            suffix = f"; residual files: {', '.join(residual)}" if residual else "; writes rolled back"
            raise ValueError(f"Binding failed: {exc}{suffix}") from exc
        return {**receipt, "receipt_path": str(receipt_path.relative_to(root))}


def workflow_status(root: Path, *, project_id: str | None = None) -> dict[str, Any]:
    return _get_workflow_summary(root, project_id=project_id)
