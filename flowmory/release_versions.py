"""Versioned dual-document manual, split Workflow/Memory entry diff, and smart rollback lock.

Pure deterministic (zero-AI) release inspection and safe whole-release rollback:
- Strictly separates Workflow vs Memory counts and item-level diffs while making
  whole-release rollback scope explicit (Workflow, Memory, and Skills view).
- Enforces live workspace ownership, approved project scope, live withdrawal filtering,
  and privacy redaction on historical diffs, archive views, and change-ledger views.
- Computes real rollback eligibility upfront (cold-archived, withdrawn, or stale collection).
- Smart version lock skips only the exact rejected content hash and flags when sources change;
  read-only preparation never mutates version-lock.json (updates happen inside publish commit).
- Flags synced projects whose on-disk entry files diverge from the active release.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowmory.dual_docs import (
    _claim_category,
    build_change_ledger_entries,
    polish_statement,
    product_release_time,
    project_product_claims,
)
from flowmory.privacy import redact_text
from flowmory.runtime_lock import guard
from flowmory.user_scope import ensure_user_scope

VERSION_LOCK_PATH = Path("state/federation/version-lock.json")
_RELEASE_ID_RE = re.compile(r"^release-[A-Za-z0-9T-]+$")
_UNSET = object()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json_if_regular(path: Path) -> dict[str, Any] | None:
    from flowmory.backup import _read_snapshot_file

    try:
        loaded = json.loads(_read_snapshot_file(path, max_bytes=64 * 1024))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError):
        return None


def _active_release_id(root: Path) -> str | None:
    pointer = _read_json_if_regular(root / "state/federation/release.json")
    if not pointer or pointer.get("status") == "paused":
        return None
    rid = pointer.get("release_id")
    return rid if isinstance(rid, str) and _RELEASE_ID_RE.fullmatch(rid) else None


def _load_release_payload(root: Path, release_id: str, *, owner_id: str | None = None) -> dict[str, Any] | None:
    from flowmory.publication import read_proven_release

    if not isinstance(release_id, str) or not _RELEASE_ID_RE.fullmatch(release_id):
        return None
    try:
        return read_proven_release(root, release_id, ensure_user_scope(root, owner_id=owner_id, create=False))[1]
    except (OSError, ValueError):
        return None


def _is_cold_archived(root: Path, release_id: str) -> bool:
    from flowmory import memory_federation as mf

    if not isinstance(release_id, str) or not _RELEASE_ID_RE.fullmatch(release_id):
        return False
    cold = root / mf.COLD_ARCHIVE_DIR / f"{release_id}.tar.gz"
    return cold.is_file() and not cold.is_symlink()


def _authorized_project_ids(root: Path) -> set[str]:
    from flowmory import project_id

    try:
        return set(project_id.active_workspace_bindings(root).values())
    except (OSError, ValueError):
        return set()


def _claim_in_project_scope(
    claim: dict[str, Any],
    *,
    approved_ids: set[str],
    requested_project_id: str | None = None,
) -> bool:
    scope = claim.get("scope")
    if scope == "global":
        return True
    if isinstance(scope, list):
        valid = [str(pid) for pid in scope if str(pid) in approved_ids]
        if not valid or len(valid) != len(scope):
            return False
        if requested_project_id is not None:
            return requested_project_id in valid
        return True
    if scope == "project":
        pid = str(claim.get("project_id") or "")
        if not pid or pid not in approved_ids:
            return False
        return requested_project_id is None or pid == requested_project_id
    return False


def _authorized_historical_claims(
    root: Path,
    payload: dict[str, Any],
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    """Apply live owner check, live withdrawal filter, and approved project scope to a release payload."""
    from flowmory import memory_federation as mf

    resolved_owner = ensure_user_scope(root, owner_id=owner_id, create=False)
    payload_owner = payload.get("owner_id")
    if payload_owner not in (None, resolved_owner):
        raise PermissionError("Historical release belongs to a different user")

    approved_ids = _authorized_project_ids(root)
    if project_id is not None and project_id not in approved_ids:
        raise PermissionError("Requested project is not approved in this workspace")

    filtered_payload = mf._filter_release(root, payload)
    claims = filtered_payload.get("claims")
    if not isinstance(claims, list):
        return []

    # Strictly enforce currently approved projects for all project-scoped historical claims.
    # When approved_ids is empty, never fall back to unapproved project maps or expose project claims.
    visible: list[dict[str, Any]] = []
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        scope = claim.get("scope")
        if scope == "global":
            visible.append(claim)
            continue
        if approved_ids and _claim_in_project_scope(
            claim, approved_ids=approved_ids, requested_project_id=project_id,
        ):
            visible.append(claim)
    return visible


def _split_active_claims(claims: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Partition active/conflicted claims strictly into Workflow vs Memory maps keyed by claim_id."""
    workflow: dict[str, dict[str, Any]] = {}
    memory: dict[str, dict[str, Any]] = {}
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        if claim.get("status") not in {"active", "conflicted"}:
            continue
        cid = str(claim.get("claim_id") or "")
        if not cid:
            continue
        if _claim_category(claim) == "workflow":
            workflow[cid] = claim
        else:
            memory[cid] = claim
    return workflow, memory


def _rollback_eligibility(
    root: Path,
    release_id: str,
    payload: dict[str, Any] | None,
    *,
    owner_id: str | None = None,
) -> tuple[bool, str | None]:
    """Check whether a release can actually be rolled back right now."""
    from flowmory import memory_federation as mf

    if payload is None:
        if _is_cold_archived(root, release_id):
            return False, "cold_archived"
        if (isinstance(release_id, str) and _RELEASE_ID_RE.fullmatch(release_id)
                and os.path.lexists(root / mf.RELEASES_DIR / f"{release_id}.json")):
            return False, "release_unverified"
        return False, "release_missing"
    try:
        resolved_owner = ensure_user_scope(root, owner_id=owner_id, create=False)
        if payload.get("owner_id") not in (None, resolved_owner):
            return False, "owner_mismatch"
    except (OSError, ValueError):
        return False, "owner_scope_unavailable"
    claims = payload.get("claims")
    if not isinstance(claims, list):
        return False, "invalid_payload"
    try:
        from flowmory.decision_store import assert_current
        assert_current(root, payload)
        mf._check_release_inventory(root, payload)
        latest = mf._rollback_baseline(root, resolved_owner)
        if latest.get('decision_guards', {}) != payload.get('decision_guards', {}):
            return False, "decision_authority_changed"
        filtered = mf._filter_release(root, payload)
        if filtered.get("claims") != claims:
            return False, "evidence_withdrawn_or_unavailable"
        collected = mf._current_collection(root)
        if payload.get("collection_release_id") and collected.get("release_id") != payload["collection_release_id"]:
            return False, "collection_generation_changed"
    except (OSError, ValueError, KeyError, TypeError):
        return False, "verification_unavailable"
    return True, None


def list_releases(
    root: Path,
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    """List retained hot and cold-archived releases with live-filtered counts and rollback eligibility."""
    from flowmory import memory_federation as mf

    root = Path(root).expanduser().resolve()
    resolved_owner = ensure_user_scope(root, owner_id=owner_id, create=False)
    active_id = _active_release_id(root)
    releases_dir = root / mf.RELEASES_DIR
    cold_dir = root / mf.COLD_ARCHIVE_DIR

    found: dict[str, dict[str, Any]] = {}
    if releases_dir.is_dir():
        for path in sorted(releases_dir.glob("release-*.json"), key=lambda p: p.name, reverse=True):
            rid = path.stem
            if not _RELEASE_ID_RE.fullmatch(rid):
                continue
            payload = _load_release_payload(root, rid, owner_id=resolved_owner)
            if payload is None:
                found[rid] = {
                    "release_id": rid, "generated_at": None, "content_sha256": None,
                    "active": rid == active_id, "cold_archived": False, "comparable": False,
                    "workflow_count": None, "memory_count": None, "rollback_eligible": False,
                    "rollback_reason": "release_unverified",
                }
                continue
            if payload.get("owner_id") not in (None, resolved_owner):
                continue
            try:
                visible_claims = _authorized_historical_claims(
                    root, payload, owner_id=resolved_owner, project_id=project_id,
                )
            except (PermissionError, ValueError, OSError):
                visible_claims = []
            active, _, _ = project_product_claims(visible_claims, now=product_release_time(payload))
            wf_map, mem_map = _split_active_claims(active)
            eligible, reason = _rollback_eligibility(root, rid, payload, owner_id=resolved_owner)
            found[rid] = {
                "release_id": rid,
                "generated_at": payload.get("generated_at"),
                "content_sha256": payload.get("content_sha256"),
                "active": (rid == active_id),
                "cold_archived": False,
                "comparable": True,
                "workflow_count": len(wf_map),
                "memory_count": len(mem_map),
                "rollback_eligible": eligible,
                "rollback_reason": reason,
            }

    if cold_dir.is_dir():
        for tar_path in sorted(cold_dir.glob("release-*.tar.gz"), key=lambda p: p.name, reverse=True):
            rid = tar_path.name[:-len(".tar.gz")]
            if rid in found or not _RELEASE_ID_RE.fullmatch(rid):
                continue
            found[rid] = {
                "release_id": rid,
                "generated_at": None,
                "content_sha256": None,
                "active": (rid == active_id),
                "cold_archived": True,
                "comparable": False,
                "workflow_count": None,
                "memory_count": None,
                "rollback_eligible": False,
                "rollback_reason": "cold_archived",
            }

    return sorted(found.values(), key=lambda row: row["release_id"], reverse=True)


def _safe_statement(claim: dict[str, Any]) -> str:
    return redact_text(polish_statement(str(claim.get("statement") or "")))[0]


def _diff_bucket(
    old_map: dict[str, dict[str, Any]],
    new_map: dict[str, dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    def _tools(claim: dict[str, Any]) -> list[str]:
        prov = claim.get("provenance") or []
        tools = {str(p.get("tool")) for p in prov if isinstance(p, dict) and p.get("tool")}
        if claim.get("tool"):
            tools.add(str(claim["tool"]))
        return sorted(tools)

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    modified: list[dict[str, Any]] = []

    for cid, claim in sorted(new_map.items()):
        if cid not in old_map:
            added.append({
                "claim_id": cid,
                "statement": _safe_statement(claim),
                "tools": _tools(claim),
            })
        else:
            before = _safe_statement(old_map[cid])
            after = _safe_statement(claim)
            if before != after:
                modified.append({
                    "claim_id": cid,
                    "before": before,
                    "after": after,
                    "tools": _tools(claim),
                })

    for cid, claim in sorted(old_map.items()):
        if cid not in new_map:
            removed.append({
                "claim_id": cid,
                "statement": _safe_statement(claim),
                "tools": _tools(claim),
            })

    return {"added": added, "removed": removed, "modified": modified}


def diff_releases(
    root: Path,
    from_release_id: str,
    to_release_id: str,
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Compare two releases with live permission/withdrawal/redaction filtering (entry-level changes)."""
    root = Path(root).expanduser().resolve()
    old_payload = _load_release_payload(root, from_release_id, owner_id=owner_id)
    new_payload = _load_release_payload(root, to_release_id, owner_id=owner_id)
    if old_payload is None:
        if _is_cold_archived(root, from_release_id):
            raise ValueError(f"Release is cold-archived and not comparable: {from_release_id}")
        raise FileNotFoundError(f"Release not available for diff: {from_release_id}")
    if new_payload is None:
        if _is_cold_archived(root, to_release_id):
            raise ValueError(f"Release is cold-archived and not comparable: {to_release_id}")
        raise FileNotFoundError(f"Release not available for diff: {to_release_id}")

    old_claims = _authorized_historical_claims(root, old_payload, owner_id=owner_id, project_id=project_id)
    new_claims = _authorized_historical_claims(root, new_payload, owner_id=owner_id, project_id=project_id)

    old_wf, old_mem = _split_active_claims(project_product_claims(old_claims, now=product_release_time(old_payload))[0])
    new_wf, new_mem = _split_active_claims(project_product_claims(new_claims, now=product_release_time(new_payload))[0])
    wf_diff = _diff_bucket(old_wf, new_wf)
    mem_diff = _diff_bucket(old_mem, new_mem)
    return {
        "diff_mode": "entry_changes",
        "from_release_id": from_release_id,
        "to_release_id": to_release_id,
        "project_id": project_id,
        "workflow": wf_diff,
        "memory": mem_diff,
        "summary": {
            "workflow": {k: len(v) for k, v in wf_diff.items()},
            "memory": {k: len(v) for k, v in mem_diff.items()},
        },
    }


def read_filtered_archive(
    root: Path,
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Return live-filtered, redacted historical archive entries for the active release."""
    root = Path(root).expanduser().resolve()
    active_id = _active_release_id(root)
    if not active_id:
        return {"release_id": None, "items": []}
    payload = _load_release_payload(root, active_id, owner_id=owner_id)
    if payload is None:
        return {"release_id": active_id, "items": []}
    visible = _authorized_historical_claims(root, payload, owner_id=owner_id, project_id=project_id)
    _, archived, _ = project_product_claims(visible, now=product_release_time(payload))
    items = [
        {
            "claim_id": str(item.get("claim_id") or ""),
            "category": _claim_category(item),
            "statement": _safe_statement(item),
            "reason": str(item.get("archive_reason") or item.get("status") or "archived"),
            "tool": str(item.get("tool") or "unknown"),
            "scope": item.get("scope"),
        }
        for item in archived
    ]
    return {"release_id": active_id, "project_id": project_id, "items": items}


def read_filtered_change_ledger(
    root: Path,
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Return live-filtered, redacted before/after change-ledger entries for the active release."""
    root = Path(root).expanduser().resolve()
    active_id = _active_release_id(root)
    if not active_id:
        return {"release_id": None, "entries": []}
    payload = _load_release_payload(root, active_id, owner_id=owner_id)
    if payload is None:
        return {"release_id": active_id, "entries": []}

    visible_current = _authorized_historical_claims(root, payload, owner_id=owner_id, project_id=project_id)
    active_pool, archived, merge_events = project_product_claims(visible_current, now=product_release_time(payload))

    # Find immediate predecessor hot release (if any) for live-filtered modification comparison.
    prev_claims: list[dict[str, Any]] | None = None
    releases = [r["release_id"] for r in list_releases(root, owner_id=owner_id, project_id=project_id) if not r["cold_archived"]]
    if active_id in releases:
        idx = releases.index(active_id)
        if idx + 1 < len(releases):
            prev_payload = _load_release_payload(root, releases[idx + 1], owner_id=owner_id)
            if prev_payload is not None:
                try:
                    visible_previous = _authorized_historical_claims(
                        root, prev_payload, owner_id=owner_id, project_id=project_id,
                    )
                    prev_claims, _, _ = project_product_claims(visible_previous, now=product_release_time(prev_payload))
                except (PermissionError, ValueError, OSError):
                    prev_claims = None

    raw_entries = build_change_ledger_entries(
        prev_claims,
        active_pool,
        archived,
        merge_events,
        timestamp=str(payload.get("generated_at") or _now_iso()),
    )
    redacted_entries = [
        {
            **entry,
            "before": redact_text(str(entry.get("before") or ""))[0],
            "after": redact_text(str(entry.get("after") or ""))[0],
        }
        for entry in raw_entries
    ]
    return {"release_id": active_id, "project_id": project_id, "entries": redacted_entries}


def version_lock_status(root: Path) -> dict[str, Any]:
    """Return current smart version-lock status (never blocks live withdrawals)."""
    root = Path(root).expanduser().resolve()
    data = _read_json_if_regular(root / VERSION_LOCK_PATH)
    if not data or not data.get("locked"):
        return {"locked": False}
    return {
        "locked": True,
        "locked_release_id": data.get("locked_release_id"),
        "rejected_release_id": data.get("rejected_release_id"),
        "rejected_content_sha256": data.get("rejected_content_sha256"),
        "locked_at": data.get("locked_at"),
        "source_changed": bool(data.get("source_changed")),
        "pending_content_sha256": data.get("pending_content_sha256"),
    }


def apply_version_lock_notice(root: Path, lock_update: dict[str, Any] | None) -> None:
    """Persist a pending source-changed version-lock update inside the publish commit boundary."""
    if not isinstance(lock_update, dict) or not lock_update.get("locked"):
        return
    root = Path(root).expanduser().resolve()
    _atomic_write_json(root / VERSION_LOCK_PATH, lock_update)


def should_hold_for_version_lock(
    root: Path,
    candidate_content_sha256: str,
    *,
    persist_notice: bool = True,
) -> dict[str, Any] | None:
    """Check whether compilation should hold back from overwriting a user-rolled-back release.

    - If candidate matches the exact rejected content hash: hold silently (`locked_skipped`).
    - If candidate differs (sources changed!): record `source_changed: True` so UI/CLI
      prompts the user to preview & unlock rather than staying silently frozen forever.
    - When `persist_notice=False` (read-only preparation), NEVER write to disk; instead
      attach `_lock_update` so the publish commit boundary persists it under the write lock.
    """
    root = Path(root).expanduser().resolve()
    lock_file = root / VERSION_LOCK_PATH
    data = _read_json_if_regular(lock_file)
    if not data or not data.get("locked"):
        return None
    locked_rid = data.get("locked_release_id")
    if not isinstance(locked_rid, str) or _active_release_id(root) != locked_rid:
        return None

    rejected_hash = data.get("rejected_content_sha256")
    if rejected_hash and candidate_content_sha256 == rejected_hash:
        return {
            "status": "locked_skipped",
            "unchanged": True,
            "release_id": locked_rid,
            "reason": "version_locked_rejected_content",
        }

    # Source actually changed — flag notice so user is never silently stuck in a stale lock.
    lock_update: dict[str, Any] | None = None
    if not data.get("source_changed") or data.get("pending_content_sha256") != candidate_content_sha256:
        lock_update = {
            **data,
            "source_changed": True,
            "pending_content_sha256": candidate_content_sha256,
            "source_changed_at": _now_iso(),
        }
        if persist_notice:
            try:
                _atomic_write_json(lock_file, lock_update)
            except OSError:
                pass
    result: dict[str, Any] = {
        "status": "locked_source_changed",
        "unchanged": True,
        "release_id": locked_rid,
        "reason": "version_locked_pending_unlock",
        "source_changed": True,
    }
    if not persist_notice and lock_update is not None:
        result["_lock_update"] = lock_update
    return result


def unlock_version(root: Path) -> dict[str, Any]:
    """Clear the smart version lock so automatic consolidation resumes."""
    root = Path(root).expanduser().resolve()
    with guard(root):
        lock_file = root / VERSION_LOCK_PATH
        if lock_file.is_file() and not lock_file.is_symlink():
            lock_file.unlink()
            return {"status": "unlocked", "locked": False}
        return {"status": "already_unlocked", "locked": False}


def plan_rollback(
    root: Path,
    target_release_id: str,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Preview whole-release rollback with eligibility, live-filtered entry diff, and affected projects."""
    from flowmory.project_sync import stale_synced_projects
    from flowmory.publication import read_proven_release

    root = Path(root).expanduser().resolve()
    target_sha256 = None
    try:
        raw, payload = read_proven_release(
            root, target_release_id, ensure_user_scope(root, owner_id=owner_id, create=False))
        target_sha256 = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError):
        payload = None
    eligible, reason = _rollback_eligibility(root, target_release_id, payload, owner_id=owner_id)
    current_id = _active_release_id(root)
    if not eligible:
        return {
            "status": "blocked",
            "scope": "whole_release",
            "reason": reason or "not_eligible",
            "target_release_id": target_release_id,
            "current_release_id": current_id,
        }

    diff = (
        diff_releases(root, current_id, target_release_id, owner_id=owner_id)
        if current_id and current_id != target_release_id and _load_release_payload(root, current_id, owner_id=owner_id)
        else None
    )
    stale = stale_synced_projects(root, verified_rollback_target=target_release_id)
    return {
        "status": "ready",
        "scope": "whole_release",
        "affected_documents": ["workflow", "memory", "skills"],
        "current_release_id": current_id,
        "target_release_id": target_release_id,
        "target_sha256": target_sha256,
        "diff": diff,
        "entry_changes": diff,
        "projects_needing_resync": stale,
    }


def apply_rollback(
    root: Path,
    target_release_id: str,
    *,
    lock: bool = True,
    expected_current_release_id: Any = _UNSET,
    expected_target_sha256: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Roll back to a verified historical release under write lock, verifying current release."""
    from flowmory import memory_federation as mf
    from flowmory.project_sync import stale_synced_projects

    root = Path(root).expanduser().resolve()
    with guard(root):
        actual_current = _active_release_id(root)
        if expected_current_release_id is not _UNSET and actual_current != expected_current_release_id:
            return {
                "status": "conflict",
                "reason": "current_release_changed",
                "expected_current_release_id": expected_current_release_id,
                "current_release_id": actual_current,
                "target_release_id": target_release_id,
            }

        preview = plan_rollback(root, target_release_id, owner_id=owner_id)
        if preview["status"] != "ready":
            return preview
        if expected_target_sha256 is not None and preview["target_sha256"] != expected_target_sha256:
            return {
                "status": "conflict", "reason": "target_release_changed",
                "current_release_id": actual_current, "target_release_id": target_release_id,
            }

        current_id = preview.get("current_release_id")
        rejected_payload = _load_release_payload(root, current_id, owner_id=owner_id) if current_id else None
        rejected_hash = (rejected_payload or {}).get("content_sha256")

        restored = mf.restore_federated_release(root, target_release_id, owner_id=owner_id,
                                                expected_sha256=preview["target_sha256"])
        if lock:
            _atomic_write_json(
                root / VERSION_LOCK_PATH,
                {
                    "schema_version": 1,
                    "locked": True,
                    "locked_release_id": target_release_id,
                    "rejected_release_id": current_id,
                    "rejected_content_sha256": rejected_hash,
                    "locked_at": _now_iso(),
                    "source_changed": False,
                    "pending_content_sha256": None,
                },
            )
        else:
            unlock_version(root)
        stale = stale_synced_projects(root, active_release_id=target_release_id)
        return {
            **restored,
            "scope": "whole_release",
            "affected_documents": ["workflow", "memory", "skills"],
            "locked": bool(lock),
            "rejected_release_id": current_id,
            "projects_needing_resync": stale,
        }


__all__ = [
    "VERSION_LOCK_PATH",
    "apply_rollback",
    "apply_version_lock_notice",
    "diff_releases",
    "list_releases",
    "plan_rollback",
    "read_filtered_archive",
    "read_filtered_change_ledger",
    "should_hold_for_version_lock",
    "unlock_version",
    "version_lock_status",
]
