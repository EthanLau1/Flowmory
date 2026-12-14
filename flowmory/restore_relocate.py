"""Post-restore project folder relocation wizard backend (Preview -> Confirm).

Security contract:
- Strictly separates project folder authorization from host file writes:
  relocation ONLY updates Flowmory's internal project maps (`state/project-map.json`
  and `state/approved-project-map.json`) and ensures a read-only brief exists.
  It NEVER writes `AGENTS.md`, `.cursorrules`, or host tool hooks.
- Two-step Preview -> Confirm using a 15-minute single-use confirmation ticket
  bound to session, restore_job_id, source_project_id, validated target folder,
  and approved-project-map hash.
- Blocks overlap with the Flowmory runtime data root and exact/nested directory
  collisions with other approved projects.
- Discovers restored projects from both processed events and verified portable
  collections, and rolls back internal writes atomically on mid-apply failure.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flowmory import local_tools, project_id as pid_mod
from flowmory.backup import _read_snapshot_file
from flowmory.context_delivery import relocation_brief
from flowmory.publication import _write_bytes
from flowmory.runtime_lock import guard

RELOCATE_PLANS_DIR = Path("state/restore-relocate-plans")
PLAN_TTL_SECONDS = 900


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _file_sha256(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _restored_source_projects(root: Path, restore_job_id: str) -> list[dict[str, str]]:
    """Collect verified restored source projects from both processed events and portable collection."""
    base = local_tools.restore_project_sources(root, restore_job_id)
    by_id: dict[str, str] = {}
    for item in base.get("projects") or []:
        sid = str(item["source_project_id"])
        by_id[sid] = str(item.get("label") or sid)

    # Also include projects backed up solely via the verified portable collector snapshot.
    try:
        from flowmory import collection

        restored_col = collection._restored_collection(root)
        if isinstance(restored_col, dict) and restored_col.get("restore_job_id") == restore_job_id:
            pmap = pid_mod.load_project_map(root)
            labels = {pid: Path(p).name or pid for p, pid in pmap.items() if isinstance(p, str)}
            for item in restored_col.get("items") or []:
                pid = item.get("project_id") if isinstance(item, dict) else None
                if isinstance(pid, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", pid):
                    by_id.setdefault(pid, labels.get(pid, pid))
    except (OSError, ValueError, KeyError, TypeError):
        pass

    from flowmory.project_export import PORTABLE, inspect_backup
    receipt_path, receipt = local_tools._restore_binding_receipt(root, restore_job_id)
    expected = receipt['manifest']['file_hashes'].get(PORTABLE)
    if expected:
        from flowmory.backup import _read_snapshot_file
        raw = _read_snapshot_file(receipt_path.parent / 'decisions-review.json', max_bytes=8 * 1024 * 1024)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('Decision restore evidence changed')
        for doc in inspect_backup(raw):
            sid = doc['project']
            if re.fullmatch(r'[A-Za-z0-9._:-]{1,200}', sid):
                by_id.setdefault(sid, sid)
    blocked = pid_mod.ambiguous_workspace_ids(root)
    return [{"source_project_id": sid, "label": by_id[sid]} for sid in sorted(by_id) if sid not in blocked]


def _validate_non_overlapping_target(root: Path, target_path: Path) -> str:
    """Validate target folder exists, is safe, and never overlaps Flowmory's data root."""
    safe_target = local_tools._safe_project(root, Path(target_path))
    canonical_path = Path(pid_mod.resolve_project_root(safe_target)).resolve()
    resolved_root = root.resolve()
    if (
        canonical_path == resolved_root
        or canonical_path.is_relative_to(resolved_root)
        or resolved_root.is_relative_to(canonical_path)
    ):
        raise ValueError("Target folder cannot overlap with the Flowmory data root")
    return str(canonical_path)


def _target_identity(path: str) -> list[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        return [info.st_dev, info.st_ino]
    finally:
        os.close(fd)


def _find_approved_collision(
    approved: dict[str, str],
    canonical_target: str,
    source_project_id: str,
) -> tuple[str | None, str | None]:
    """Check exact and parent/child nested collisions against other approved projects."""
    target = Path(canonical_target).resolve()
    for existing_str, existing_pid in approved.items():
        if existing_pid == source_project_id:
            continue
        existing = Path(existing_str).resolve()
        if existing == target:
            return "target_path_already_bound_to_other_project", existing_pid
        if target.is_relative_to(existing) or existing.is_relative_to(target):
            return "target_path_overlaps_other_project", existing_pid
    return None, None


def _restore_file_snapshot(path: Path, original_bytes: bytes | None) -> None:
    if original_bytes is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes(original_bytes)
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def list_relocation_status(root: Path, restore_job_id: str) -> dict[str, Any]:
    """List immutable source projects from an activated restore job and their local relocation status."""
    root = Path(root).expanduser().resolve()
    sources = _restored_source_projects(root, restore_job_id)
    approved = pid_mod.load_approved_project_map(root)
    id_to_path = {pid: path for path, pid in approved.items()}

    rows: list[dict[str, Any]] = []
    for item in sources:
        sid = str(item["source_project_id"])
        mapped_path = id_to_path.get(sid)
        rows.append({
            "source_project_id": sid,
            "label": item.get("label") or sid,
            "status": "relocated" if mapped_path else "pending",
            "mapped_path": mapped_path,
        })
    return {
        "restore_job_id": restore_job_id,
        "projects": rows,
        "pending_count": sum(1 for r in rows if r["status"] == "pending"),
        "relocated_count": sum(1 for r in rows if r["status"] == "relocated"),
    }


def plan_relocation(
    root: Path,
    *,
    restore_job_id: str,
    source_project_id: str,
    target_path: Path,
    session_key: str | None = None,
    ttl_seconds: int = PLAN_TTL_SECONDS,
) -> dict[str, Any]:
    """Validate target directory and issue a 15-minute single-use relocation confirmation ticket."""
    root = Path(root).expanduser().resolve()
    if not isinstance(source_project_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", source_project_id):
        raise ValueError("Invalid source_project_id")
    known_ids = {item["source_project_id"] for item in _restored_source_projects(root, restore_job_id)}
    if source_project_id not in known_ids:
        raise ValueError("Source project is not present in the activated snapshot")

    canonical_target = _validate_non_overlapping_target(root, target_path)
    approved = pid_mod.load_approved_project_map(root)
    collision_reason, existing_owner = _find_approved_collision(approved, canonical_target, source_project_id)
    if collision_reason:
        return {
            "status": "blocked",
            "reason": collision_reason,
            "restore_job_id": restore_job_id,
            "source_project_id": source_project_id,
            "target_path": canonical_target,
            "existing_project_id": existing_owner,
        }

    approved_map_path = root / "state/approved-project-map.json"
    now = _now_utc()
    expires_at = (now + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat(timespec="seconds")
    ticket_body = {
        "schema_version": 1,
        "status": "pending",
        "root": str(root),
        "session_key": session_key,
        "restore_job_id": restore_job_id,
        "source_project_id": source_project_id,
        "target_path": canonical_target,
        "target_identity": _target_identity(canonical_target),
        "approved_map_before_hash": _file_sha256(approved_map_path),
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": expires_at,
        "nonce": secrets.token_hex(8),
    }
    plan_hash = hashlib.sha256(
        json.dumps(ticket_body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    record = {**ticket_body, "plan_hash": plan_hash}
    _atomic_write_json(root / RELOCATE_PLANS_DIR / f"{plan_hash}.json", record)

    return {
        "status": "ready",
        "restore_job_id": restore_job_id,
        "source_project_id": source_project_id,
        "target_path": canonical_target,
        "target_name": Path(canonical_target).name,
        "already_mapped": (approved.get(canonical_target) == source_project_id),
        "writes_host_files": False,
        "plan_hash": plan_hash,
        "expires_at": expires_at,
    }


def confirm_relocation(
    root: Path,
    *,
    plan_hash: str,
    session_key: str | None = None,
) -> dict[str, Any]:
    """Atomically apply a verified relocation ticket under the runtime write lock (no host file writes)."""
    root = Path(root).expanduser().resolve()
    if not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash):
        raise ValueError("Invalid relocation confirmation ticket")

    with guard(root):
        ticket_path = root / RELOCATE_PLANS_DIR / f"{plan_hash}.json"
        if not ticket_path.is_file() or ticket_path.is_symlink():
            raise ValueError("Relocation confirmation ticket not found; preview again")
        ticket = json.loads(ticket_path.read_bytes().decode("utf-8"))
        if not isinstance(ticket, dict) or ticket.get("plan_hash") != plan_hash:
            raise ValueError("Invalid relocation confirmation ticket")
        if ticket.get("status") != "pending":
            raise ValueError("Relocation confirmation ticket was already used; preview again")
        expires_at = datetime.fromisoformat(str(ticket.get("expires_at") or ""))
        if _now_utc() > expires_at:
            raise ValueError("Relocation confirmation ticket expired; preview again")
        if ticket.get("root") != str(root):
            raise ValueError("Relocation confirmation ticket does not match this workspace")
        if ticket.get("session_key") is not None and ticket.get("session_key") != session_key:
            raise PermissionError("Relocation confirmation ticket belongs to a different session")

        approved_map_path = root / "state/approved-project-map.json"
        if _file_sha256(approved_map_path) != ticket.get("approved_map_before_hash"):
            raise ValueError("Approved project map changed after preview; preview again")

        restore_job_id = str(ticket["restore_job_id"])
        source_project_id = str(ticket["source_project_id"])
        target_str = str(ticket["target_path"])

        known_ids = {item["source_project_id"] for item in _restored_source_projects(root, restore_job_id)}
        if source_project_id not in known_ids:
            raise ValueError("Source project is not present in the activated snapshot")
        if (_validate_non_overlapping_target(root, Path(target_str)) != target_str
                or _target_identity(target_str) != ticket.get("target_identity")):
            raise ValueError("Target project directory changed after preview; preview again")

        amap_current = pid_mod.load_approved_project_map(root)
        collision_reason, _ = _find_approved_collision(amap_current, target_str, source_project_id)
        if collision_reason:
            raise ValueError(f"Target directory conflicts with another approved project: {collision_reason}")

        project_map_path = root / "state/project-map.json"
        brief_rel = Path("wiki/read/briefs") / f"{source_project_id}.md"
        brief_abs = root / brief_rel

        orig_pmap = project_map_path.read_bytes() if project_map_path.is_file() else None
        orig_amap = approved_map_path.read_bytes() if approved_map_path.is_file() else None
        try:
            orig_brief = _read_snapshot_file(brief_abs, max_bytes=4096)
        except FileNotFoundError:
            orig_brief = None
        brief_changed = False

        try:
            # Update ONLY internal Flowmory project maps (never write AGENTS.md or host tool config!)
            if _target_identity(target_str) != ticket["target_identity"]:
                raise ValueError("Target project directory changed after preview; preview again")
            pmap = {path: pid for path, pid in pid_mod.load_project_map(root).items()
                    if pid != source_project_id or path == target_str}
            pmap[target_str] = source_project_id
            pid_mod.save_project_map(root, pmap)

            amap = {k: v for k, v in amap_current.items() if v != source_project_id or k == target_str}
            amap[target_str] = source_project_id
            pid_mod.save_approved_project_map(root, amap)

            initial_brief = relocation_brief(source_project_id, target_str)
            previous_placeholder = any(pid == source_project_id
                                       and orig_brief == relocation_brief(pid, previous_path)
                                       for previous_path, pid in amap_current.items())
            if orig_brief is None or (previous_placeholder and orig_brief != initial_brief):
                brief_changed = True
                _write_bytes(root, brief_rel, initial_brief)

            ticket["status"] = "applied"
            ticket["applied_at"] = _now_iso()
            _atomic_write_json(ticket_path, ticket)
        except Exception:
            rollback_files = [
                (approved_map_path, orig_amap),
                (project_map_path, orig_pmap),
            ]
            if brief_changed:
                rollback_files.insert(0, (brief_abs, orig_brief))
            for path, original in rollback_files:
                try:
                    _restore_file_snapshot(path, original)
                except OSError:
                    pass
            raise

        return {
            "status": "relocated",
            "restore_job_id": restore_job_id,
            "source_project_id": source_project_id,
            "target_path": target_str,
            "writes_host_files": False,
            "next_step": "open_screen_2_to_sync",
        }


__all__ = [
    "PLAN_TTL_SECONDS",
    "RELOCATE_PLANS_DIR",
    "confirm_relocation",
    "list_relocation_status",
    "plan_relocation",
]
