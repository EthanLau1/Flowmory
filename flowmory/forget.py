"""Selective forgetting of stored events.

The hub follows the user's preference for **explicit control of memory**:
any time a user wants to remove a stored event, ``flowmory forget <event_id>``
deletes the underlying file, the event-index ledger entry, and removes
the matching bullet from its project memory page. The CLI exposes a
``--dry-run`` flag so the operation is reviewable first.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path

from flowmory import dedup, inbox
from flowmory.runtime_lock import runtime_locked


@dataclass(frozen=True)
class ForgetResult:
    event_id: str
    deleted_files: tuple[Path, ...]
    index_updated: bool
    page_updated: bool
    page_path: Path | None
    invalidated_pages: tuple[Path, ...] = ()
    invalidated_candidates: tuple[Path, ...] = ()
    requires_review: tuple[Path, ...] = ()


def _load_index(root: Path) -> dict[str, dict]:
    return dedup.load_event_index(root)


def _save_index(root: Path, index: dict[str, dict]) -> None:
    dedup.save_event_index(root, index)


def _safe_text_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _safe_json_write(path: Path, payload: dict | list) -> None:
    _safe_text_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _has_no_symlink_components(root: Path, candidate: Path) -> bool:
    current = candidate
    while current != root and current != current.parent:
        if current.is_symlink():
            return False
        current = current.parent
    return not root.is_symlink()


def _is_safe_data_path(root: Path, target: Path | str) -> bool:
    try:
        r = root.resolve()
        p = Path(target)
        candidate = p if p.is_absolute() else (r / p)
        if not _has_no_symlink_components(r, candidate):
            return False
        resolved = candidate.resolve()
        if not resolved.is_relative_to(r) or resolved == r:
            return False
        rel_parts = resolved.relative_to(r).parts
        if not rel_parts or rel_parts[0] not in ("wiki", "state", "projects", "raw"):
            return False
        return True
    except Exception:
        return False


def _is_safe_view_path(root: Path, target: Path | str) -> bool:
    """Strictly allow pausing only markdown reading views inside wiki/ or state/federation/releases/."""
    if not _is_safe_data_path(root, target):
        return False
    try:
        r = root.resolve()
        p = Path(target)
        resolved = (p if p.is_absolute() else (r / p)).resolve()
        if resolved.suffix.lower() != ".md":
            return False
        rel_posix = resolved.relative_to(r).as_posix()
        return rel_posix.startswith("wiki/") or rel_posix.startswith("state/federation/releases/")
    except Exception:
        return False


def _claim_references_event(claim: dict, event_id: str) -> bool:
    if not isinstance(claim, dict):
        return False
    if event_id in (claim.get("evidence_ids") or []) or event_id in (claim.get("counterevidence_ids") or []):
        return True
    for inp in claim.get("publication_inputs") or []:
        if isinstance(inp, dict) and (
            event_id in (inp.get("evidence_ids") or [])
            or event_id in (inp.get("counterevidence_ids") or [])
        ):
            return True
    for prov_key in ("provenance", "support_provenance", "superseded_provenance"):
        for p in claim.get(prov_key) or []:
            if isinstance(p, dict) and p.get("event_id") == event_id:
                return True
    return False


def _collect_claim_project_ids(claim: dict) -> set[str]:
    pids: set[str] = set()
    if not isinstance(claim, dict):
        return pids
    scope = claim.get("scope")
    if isinstance(scope, list):
        pids.update(str(s) for s in scope if isinstance(s, str) and s)
    if isinstance(claim.get("project_id"), str) and claim["project_id"]:
        pids.add(claim["project_id"])
    return pids


def _find_event_file(root: Path, event_id: str) -> Path | None:
    """Locate the canonical event file under any bucket subdirectory."""

    for bucket in ("inbox", "processed", "rejected", "failed"):
        for day_dir in (root / "raw" / "events" / bucket).iterdir() if (root / "raw" / "events" / bucket).is_dir() else []:
            if not day_dir.is_dir():
                continue
            candidate = day_dir / f"{event_id}.json"
            if candidate.is_file():
                return candidate
    return None


def _remove_bullet_from_project_page(
    path: Path,
    event_id: str,
    *,
    index_info: dict | None = None,
    raw_payload: dict | None = None,
) -> bool:
    """Strip the line that carries this event's contribution to the page.

    Matching strategy (in priority order):
    1. Bullet line whose trailing annotation includes the event_id hash.
    2. Bullet line whose timestamp prefix equals the event's ISO 8601
       timestamp (from ``index_info``) and whose body matches the event's
       task / verification text.
    3. Bullet line whose body contains ``event_id`` (legacy fallback).
    """

    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    iso_seconds = None  # ISO without ms / tz offset for comparison.
    if index_info and index_info.get("timestamp"):
        full = str(index_info["timestamp"])
        # Normalize: split on ms, drop tz offset (e.g. +08:00).
        iso_seconds = full.split(".")[0]
        if "+" in iso_seconds:
            iso_seconds = iso_seconds.split("+")[0]
        if iso_seconds.endswith("Z"):
            iso_seconds = iso_seconds[:-1]
    bullet_text_hint = None
    if raw_payload is not None:
        task = raw_payload.get("task")
        if isinstance(task, str) and task:
            bullet_text_hint = task

    candidate_event_ids = {event_id}
    if len(event_id) >= 8:
        candidate_event_ids.add(event_id[:8])

    kept: list[str] = []
    removed = False
    for line in lines:
        if not line.startswith("- "):
            kept.append(line)
            continue

        parts = line[2:].split(" — ", 1)
        if len(parts) != 2:
            kept.append(line)
            continue
        ts_part, body = parts[0].strip(), parts[1]

        if any(eid in line for eid in candidate_event_ids):
            removed = True
            continue
        # Compare normalised (no tz offset, no fractional second) so that
        # the bullet prefix ``2026-07-11T22:04:45+08:00`` matches the
        # event's stored ``timestamp`` regardless of timezone.
        line_ts_normalised = ts_part.split("+")[0].rstrip("Z")
        if iso_seconds and line_ts_normalised == iso_seconds:
            if bullet_text_hint is None or bullet_text_hint in body:
                removed = True
                continue
        kept.append(line)
    if removed:
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return removed


def _invalidate_derived_candidates(root: Path, event_id: str) -> tuple[Path, ...]:
    """Withdraw candidates whose evidence or counterevidence uses this event."""

    invalidated: list[Path] = []
    for directory in (root / "state" / "candidates", root / "state" / "analysis" / "candidates"):
        if not directory.is_dir():
            continue
        for path in directory.glob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if any(
                isinstance(payload.get(key), list) and event_id in payload[key]
                for key in ("evidence_ids", "counterevidence_ids")
            ):
                if payload.get("state") != "rejected" or payload.get("withdrawal_reason") != "source_event_forgotten":
                    payload["state"] = "rejected"
                    payload["withdrawal_reason"] = "source_event_forgotten"
                    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    invalidated.append(path)
    return tuple(invalidated)


def _invalidate_promoted_pages(root: Path, event_id: str) -> tuple[Path, ...]:
    """Withdraw generated global pages backed by the forgotten event."""

    base = root / "wiki" / "global"
    if not base.is_dir():
        return ()
    invalidated: list[Path] = []
    for path in base.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n"):
            continue
        parts = text.split("---", 2)
        if len(parts) != 3 or not re.search(r"^claim_key:[ \t]*\S+", parts[1], re.MULTILINE):
            continue
        match = re.search(r"^event_ids:[ \t]*\[([^\]]*)\][ \t]*$", parts[1], re.MULTILINE)
        if match is None or event_id not in {value.strip() for value in match.group(1).split(",")}:
            continue
        frontmatter, changed = re.subn(
            r"^status:[ \t]*approved[ \t]*$", "status: source_withdrawn", parts[1], count=1, flags=re.MULTILINE
        )
        if changed:
            path.write_text(f"---{frontmatter}---{parts[2]}", encoding="utf-8")
            invalidated.append(path)
    return tuple(invalidated)


@runtime_locked
def forget_event(root: Path, event_id: str) -> ForgetResult:
    root = root.resolve()
    from flowmory.memory_federation import _load_withdrawn_state

    excluded, forgotten, paused, _ = _load_withdrawn_state(root)
    ledger_path = root / "state/local-withdrawn-ledger.json"
    if not _is_safe_data_path(root, ledger_path):
        raise ValueError("Withdrawal ledger path is unsafe")
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.is_file() else {}
    ledger.update(schema_version=1, excluded_paths=excluded,
                  forgotten_event_ids=sorted(forgotten | {event_id}), paused_projects=sorted(paused))
    # Persist withdrawal before removing evidence so a partial failure cannot revive it.
    _safe_json_write(ledger_path, ledger)

    deleted: list[Path] = []

    # Remove the file itself under every bucket.
    target = _find_event_file(root, event_id)
    raw_payload = None
    if target is not None:
        try:
            raw_payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        target.unlink()
        deleted.append(target)

    # Drop the index entry.
    index = _load_index(root)
    info = index.pop(event_id, None)
    if index is not None and info is not None:
        _save_index(root, index)

    invalidated_candidates = _invalidate_derived_candidates(root, event_id)
    invalidated_pages = _invalidate_promoted_pages(root, event_id)

    pid = str(info.get("project_id")) if info and info.get("project_id") else (
        str(raw_payload.get("project_id")) if isinstance(raw_payload, dict) and raw_payload.get("project_id") else None
    )

    page_updated = False
    page_path: Path | None = None
    requires_review: list[Path] = list(invalidated_pages)
    if pid:
        from flowmory import project_memory

        page_path = project_memory.project_page_path(root, pid)
        reconciled = project_memory.reconcile_forgotten_event(
            root, pid, event_id
        )
        legacy_cleaned = _remove_bullet_from_project_page(
            page_path,
            event_id,
            index_info=info,
            raw_payload=raw_payload,
        )
        page_updated = reconciled or legacy_cleaned
        if page_path.is_file():
            requires_review.append(page_path)
    if requires_review:
        warnings.warn(
            "forgotten source may remain in pages requiring review: "
            + ", ".join(str(path) for path in requires_review),
            stacklevel=3,
        )

    affected_pids: set[str] = {pid} if pid else set()
    scrubbed_any = False
    affected_releases: set[str] = set()

    # Scrub claims referencing the forgotten event from releases and claims.json first,
    # collecting all affected project IDs so their reading views are also paused.
    rel_dir = root / "state/federation/releases"
    if rel_dir.is_dir() and _is_safe_data_path(root, rel_dir):
        for r_file in rel_dir.glob("*.json"):
            if not _is_safe_data_path(root, r_file) or not r_file.is_file():
                continue
            try:
                r_data = json.loads(r_file.read_text(encoding="utf-8"))
                if isinstance(r_data, dict) and isinstance(r_data.get("claims"), list):
                    kept_claims = []
                    for c in r_data["claims"]:
                        if _claim_references_event(c, event_id):
                            scrubbed_any = True
                            affected_pids.update(_collect_claim_project_ids(c))
                        else:
                            kept_claims.append(c)
                    if len(kept_claims) != len(r_data["claims"]):
                        affected_releases.add(r_file.stem)
                        r_data["claims"] = kept_claims
                        _safe_json_write(r_file, r_data)
            except Exception:
                pass

    claims_file = root / "state/federation/claims.json"
    if claims_file.is_file() and _is_safe_data_path(root, claims_file):
        try:
            c_data = json.loads(claims_file.read_text(encoding="utf-8"))
            if isinstance(c_data, list):
                kept_c = []
                for c in c_data:
                    if _claim_references_event(c, event_id):
                        scrubbed_any = True
                        affected_pids.update(_collect_claim_project_ids(c))
                    else:
                        kept_c.append(c)
                if len(kept_c) != len(c_data):
                    _safe_json_write(claims_file, kept_c)
            elif isinstance(c_data, dict) and isinstance(c_data.get("claims"), list):
                kept_c = []
                for c in c_data["claims"]:
                    if _claim_references_event(c, event_id):
                        scrubbed_any = True
                        affected_pids.update(_collect_claim_project_ids(c))
                    else:
                        kept_c.append(c)
                if len(kept_c) != len(c_data["claims"]):
                    c_data["claims"] = kept_c
                    _safe_json_write(claims_file, c_data)
        except Exception:
            pass

    # Pause affected reading views across all historical releases in published-view-manifest.json
    manifest_file = root / "state/federation/published-view-manifest.json"
    pause_notice = (
        "---\ntitle: Service Paused\nstatus: paused\nreason: source_event_forgotten\n---\n\n"
        "# Service Paused\n\nContent paused pending re-federation after forgotten source.\n"
    )
    for release_id in affected_releases:
        for suffix in ("workflow", "conflicts"):
            target = rel_dir / f"{release_id}-{suffix}.md"
            if _is_safe_view_path(root, target) and target.is_file():
                _safe_text_write(target, pause_notice)
    if manifest_file.is_file() and _is_safe_data_path(root, manifest_file):
        try:
            m_data = json.loads(manifest_file.read_text(encoding="utf-8"))
            projects_manifest = m_data.get("projects") if isinstance(m_data.get("projects"), dict) else {}
            for apid in affected_pids:
                if apid in projects_manifest and isinstance(projects_manifest[apid], dict):
                    proj_info = projects_manifest[apid]
                    c_rel = proj_info.get("canonical_path")
                    if isinstance(c_rel, str) and c_rel:
                        c_path = root / c_rel
                        if _is_safe_view_path(root, c_path) and c_path.is_file():
                            _safe_text_write(c_path, pause_notice)
                    for r_paths in (proj_info.get("release_paths") or {}).values():
                        if not isinstance(r_paths, list):
                            continue
                        for rp in r_paths:
                            if not isinstance(rp, str) or not rp:
                                continue
                            target_p = root / rp
                            if _is_safe_view_path(root, target_p) and target_p.is_file():
                                _safe_text_write(target_p, pause_notice)
            if not affected_pids or invalidated_pages or scrubbed_any:
                for gp in m_data.get("global_paths") or [
                    "wiki/read/index.md",
                    "wiki/read/memory.md",
                    "wiki/read/workflow.md",
                    "wiki/unified/workflow-memory.md",
                    "wiki/unified/conflicts.md",
                ]:
                    if not isinstance(gp, str) or not gp:
                        continue
                    target_p = root / gp
                    if _is_safe_view_path(root, target_p) and target_p.is_file():
                        _safe_text_write(target_p, pause_notice)
        except Exception:
            if affected_pids:
                paused_set = set(ledger.get("paused_projects") or [])
                paused_set.update(affected_pids)
                ledger["paused_projects"] = sorted(paused_set)

    _safe_text_write(ledger_path, json.dumps(ledger, ensure_ascii=False, indent=2) + "\n")

    return ForgetResult(
        event_id=event_id,
        deleted_files=tuple(deleted),
        index_updated=info is not None,
        page_updated=page_updated,
        page_path=page_path,
        invalidated_pages=invalidated_pages,
        invalidated_candidates=invalidated_candidates,
        requires_review=tuple(requires_review),
    )


def apply_retention(
    root: Path,
    *,
    bucket: str,
    older_than_days: int,
    now_epoch: float | None = None,
) -> tuple[Path, ...]:
    """Delete event JSON files older than ``older_than_days`` from one bucket.

    Returns the list of files removed. ``now_epoch`` exists so tests can
    pin time without monkeypatching the OS clock. A retention=0 deletes
    every file (kept as a safety hatch but the CLI defaults to a sane
    30 to prevent accidental wipes).
    """

    import time

    if bucket not in inbox.VALID_BUCKETS:
        raise ValueError(f"invalid bucket: {bucket}")
    if older_than_days < 0:
        raise ValueError("older_than_days must be >= 0")
    if bucket == "inbox":
        # Never auto-delete pending events; preserve safety.
        return ()

    base = root / "raw" / "events" / bucket
    if not base.is_dir():
        return ()

    threshold = time.time() - older_than_days * 86400
    if now_epoch is not None:
        threshold = now_epoch - older_than_days * 86400

    removed: list[Path] = []
    for day_dir in sorted(base.iterdir()):
        if not day_dir.is_dir():
            continue
        for path in sorted(day_dir.glob("*.json")):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < threshold:
                try:
                    path.unlink()
                    removed.append(path)
                except OSError:
                    continue
    return tuple(removed)


__all__ = ["ForgetResult", "apply_retention", "forget_event"]
