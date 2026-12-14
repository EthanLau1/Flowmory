"""One-click, bounded, zero-AI project entry synchronization (AGENTS.md & tool files).

Verifies each approved project's committed brief and writes a current, scoped
read command into a dedicated managed fence
(`<!-- FLOWMORY:SYNC:START --> ... <!-- FLOWMORY:SYNC:END -->`) — isolated from
legacy tool-binding fences (`<!-- FLOWMORY:START -->`) — while preserving user
text, CRLF line endings, and trailing whitespace byte-for-byte.

Hardened 3-step safety gate:
1. Both sync and remove previews issue single-use, 15-minute confirmation tickets
   binding session, operation type (`sync`/`remove`), approved project and physical
   directory, full target set, active release/brief hash (for sync), and file hashes.
2. Confirm verifies and executes under the same runtime write lock; partial multi-file
   or ledger write failures roll back atomically and record `needs_review` if complete
   rollback cannot be confirmed.
3. Web previews expose only relative paths and Flowmory-managed block diffs (never
   full hand-written user rules).
4. Status overlays the current approved project map with the sync ledger AND verifies
   on-disk target files before reporting `up_to_date`, while flagging possible local
   leftovers after source retraction.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable

from flowmory.dual_docs import OWNED_DOC_MARKER
from flowmory.runtime_lock import guard

FENCE_START = "<!-- FLOWMORY:SYNC:START -->"
FENCE_END = "<!-- FLOWMORY:SYNC:END -->"
MAX_SYNC_BYTES = 4096
PLAN_TTL_SECONDS = 900

SYNC_PLANS_DIR = Path("state/project-sync-plans")
SYNC_LEDGER_PATH = Path("state/project-sync-ledger.json")

DEFAULT_TARGETS: tuple[str, ...] = ("AGENTS.md",)
ALLOWED_TARGETS: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursor/rules/flowmory.mdc",
    ".traerules",
    "OPENCODE.md",
)

_PAD_RE = re.compile(r"^<!-- flowmory-pad:([012]) -->(?:\r?\n)?")


class SyncNeedsReviewError(RuntimeError):
    """Raised when a sync/remove write or ledger failure cannot confirm complete rollback."""

    def __init__(self, message: str, *, project_id: str, rollback_errors: list[str]):
        super().__init__(message)
        self.project_id = project_id
        self.rollback_errors = rollback_errors


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().astimezone().isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _read_exact_text(path: Path) -> str:
    """Read UTF-8 text without translating CRLF line endings."""
    return path.read_bytes().decode("utf-8")


def _detect_eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _normalize_targets(targets: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    if not targets:
        raise ValueError("At least one sync target is required")
    seen: list[str] = []
    for rel in targets:
        if not isinstance(rel, str) or rel not in ALLOWED_TARGETS:
            raise ValueError(f"Unsupported sync target: {rel}")
        if rel not in seen:
            seen.append(rel)
    return tuple(seen)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _load_sync_ledger(root: Path) -> dict[str, Any]:
    path = root / SYNC_LEDGER_PATH
    if not path.is_file() or path.is_symlink():
        return {"schema_version": 2, "projects": {}}
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("projects"), dict):
            # Old ledgers used project IDs as keys. A shared scope can now have
            # a distinct editable tool entry in each approved directory.
            rows = {entry["project_path"]: entry for entry in data["projects"].values()
                    if isinstance(entry, dict) and isinstance(entry.get("project_id"), str)
                    and isinstance(entry.get("project_path"), str) and Path(entry["project_path"]).is_absolute()}
            return {"schema_version": 2, "projects": rows}
    except (OSError, ValueError):
        pass
    return {"schema_version": 2, "projects": {}}


def _record_sync_ledger(
    root: Path,
    *,
    project_id: str,
    project_path: str,
    release_id: str,
    brief_sha256: str,
    targets: list[str],
    target_hashes: dict[str, str],
) -> None:
    ledger = _load_sync_ledger(root)
    existing = ledger["projects"].get(project_path, {})
    merged_targets = sorted(set(existing.get("targets") or []) | set(targets))
    merged_hashes = dict(existing.get("target_hashes") or {})
    merged_hashes.update(target_hashes)
    ledger["projects"][project_path] = {
        "project_id": project_id,
        "project_path": project_path,
        "release_id": release_id,
        "brief_sha256": brief_sha256,
        "targets": merged_targets,
        "target_hashes": merged_hashes,
        "status": "synced",
        "needs_review_reason": None,
        "synced_at": _now_iso(),
    }
    _atomic_write_json(root / SYNC_LEDGER_PATH, ledger)


def _remove_from_sync_ledger(root: Path, *, project_path: str, cleaned_targets: list[str]) -> None:
    ledger = _load_sync_ledger(root)
    entry = ledger["projects"].get(project_path)
    if not isinstance(entry, dict):
        return
    cleaned_set = set(cleaned_targets)
    recorded_targets = entry.get("targets") or []
    if not cleaned_set.intersection(recorded_targets):
        return
    remaining = [target for target in recorded_targets if target not in cleaned_set]
    target_hashes = {
        k: v for k, v in (entry.get("target_hashes") or {}).items()
        if k not in cleaned_set
    }
    if remaining:
        entry["targets"] = remaining
        entry["target_hashes"] = target_hashes
        entry["updated_at"] = _now_iso()
    else:
        ledger["projects"].pop(project_path, None)
    _atomic_write_json(root / SYNC_LEDGER_PATH, ledger)


def _mark_ledger_needs_review(
    root: Path,
    *,
    project_id: str,
    project_path: str,
    reason: str,
    rollback_errors: list[str],
) -> None:
    try:
        ledger = _load_sync_ledger(root)
        existing = ledger["projects"].get(project_path, {})
        ledger["projects"][project_path] = {
            **existing,
            "project_id": project_id,
            "project_path": project_path,
            "status": "needs_review",
            "needs_review_reason": reason,
            "rollback_errors": list(rollback_errors),
            "updated_at": _now_iso(),
        }
        _atomic_write_json(root / SYNC_LEDGER_PATH, ledger)
    except OSError:
        pass


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse simple key: value YAML frontmatter from a brief card."""
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    parts = normalized.split("\n---\n", 1)
    if len(parts) != 2:
        return {}, normalized
    meta: dict[str, str] = {}
    for line in parts[0].splitlines()[1:]:
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip()] = val.strip()
    return meta, parts[1]


def extract_sync_body(
    brief_text: str,
    *,
    expected_project_id: str,
    max_bytes: int = MAX_SYNC_BYTES,
) -> dict[str, Any]:
    """Validate a verified project brief and build its fenced sync block.

    Strips whole-file ownership markers from inside the fenced block so Flowmory's
    collector never skips the user's hand-written rules above the fence; the
    `FLOWMORY:SYNC:START/END` fence itself is stripped by `native_sources.without_read_pointers()`.
    """
    from flowmory.privacy import redact_text

    if not isinstance(brief_text, str) or not brief_text.strip():
        return {"status": "blocked", "reason": "verified_brief_unavailable"}

    raw_bytes = len(brief_text.encode("utf-8"))
    meta, body = _parse_frontmatter(brief_text)
    if meta.get("status") == "blocked":
        return {
            "status": "blocked",
            "reason": meta.get("reason") or "important_rules_exceed_token_budget",
            "release_id": meta.get("release_id"),
            "brief_bytes": raw_bytes,
        }
    if meta.get("status") != "active":
        return {"status": "blocked", "reason": "brief_not_active", "brief_bytes": raw_bytes}
    if meta.get("project_id") != expected_project_id:
        return {"status": "blocked", "reason": "project_id_mismatch", "brief_bytes": raw_bytes}
    if raw_bytes > max_bytes:
        return {
            "status": "blocked",
            "reason": "important_rules_exceed_token_budget",
            "brief_bytes": raw_bytes,
        }

    cleaned_lines = [
        line for line in body.splitlines()
        if line.strip() not in {
            OWNED_DOC_MARKER,
            "<!-- FLOWMORY-COMPANION:OWNED -->",
            "<!-- FLOWMORY-COLLECTION:OWNED -->",
        }
    ]
    clean_body = "\n".join(cleaned_lines).strip()
    clean_body, _ = redact_text(clean_body)
    if not clean_body:
        return {"status": "blocked", "reason": "brief_empty", "brief_bytes": raw_bytes}

    fenced = f"{FENCE_START}\n{clean_body}\n{FENCE_END}"
    return {
        "status": "ready",
        "release_id": meta.get("release_id") or "",
        "project_id": expected_project_id,
        "brief_bytes": raw_bytes,
        "brief_sha256": _sha256_text(brief_text),
        "clean_body": clean_body,
        "fenced_block": fenced,
    }


def _extract_pad_count(existing: str, start_idx: int, end_idx: int) -> int | None:
    inner = existing[start_idx + len(FENCE_START):end_idx]
    if inner.startswith("\r\n"):
        inner = inner[2:]
    elif inner.startswith("\n"):
        inner = inner[1:]
    match = _PAD_RE.match(inner)
    return int(match.group(1)) if match else None


def _find_standalone_fences(text: str, start: str = FENCE_START, end: str = FENCE_END) -> list[tuple[int, int]]:
    """Locate standalone Flowmory sync fence pairs outside markdown fenced code blocks."""
    lines = text.splitlines(keepends=True)
    offset = 0
    in_code_fence: str | None = None
    starts: list[int] = []
    ends: list[int] = []
    for line in lines:
        stripped = line.strip()
        if re.match(r"^(?:`{3,}|~{3,})", stripped):
            marker = stripped[:3]
            if in_code_fence == marker:
                in_code_fence = None
            elif in_code_fence is None:
                in_code_fence = marker
        elif in_code_fence is None:
            if stripped == start:
                starts.append(offset + line.index(start))
            elif stripped == end:
                ends.append(offset + line.index(end))
        offset += len(line)
    if len(starts) == 0 and len(ends) == 0:
        return []
    if len(starts) != len(ends) or len(starts) > 1:
        raise ValueError("Incomplete or duplicate Flowmory managed fence in target file")
    if ends[0] < starts[0]:
        raise ValueError("Malformed Flowmory managed fence order in target file")
    return [(starts[0], ends[0])]


def _extract_managed_block(text: str) -> str:
    """Return ONLY the Flowmory sync managed block (stripping internal pad markers), or ''."""
    pairs = _find_standalone_fences(text)
    if not pairs:
        return ""
    start_idx, end_idx = pairs[0]
    inner = text[start_idx + len(FENCE_START):end_idx].replace("\r\n", "\n")
    if inner.startswith("\n"):
        inner = inner[1:]
    inner = _PAD_RE.sub("", inner, count=1).strip()
    return f"{FENCE_START}\n{inner}\n{FENCE_END}" if inner else ""


def _inject_pad_marker(fenced_block: str, pad_count: int, eol: str) -> str:
    """Record exact added separator EOL count inside the fence so remove restores original bytes."""
    normalized = fenced_block.strip().replace("\r\n", "\n")
    if normalized.startswith(FENCE_START + "\n"):
        rest = _PAD_RE.sub("", normalized[len(FENCE_START) + 1:], count=1)
        normalized = f"{FENCE_START}\n<!-- flowmory-pad:{pad_count} -->\n{rest}"
    return normalized.replace("\n", eol)


def merge_fenced_content(existing: str, fenced_block: str, *, is_cursor_mdc: bool = False) -> str:
    """Insert or replace ONLY the managed Flowmory sync fence without altering user EOLs or legacy fences."""
    pairs = _find_standalone_fences(existing)
    eol = _detect_eol(existing)

    if len(pairs) == 1:
        start_idx, end_idx = pairs[0]
        existing_pad = _extract_pad_count(existing, start_idx, end_idx)
        block = (
            _inject_pad_marker(fenced_block, existing_pad, eol)
            if existing_pad is not None
            else fenced_block.strip().replace("\r\n", "\n").replace("\n", eol)
        )
        return existing[:start_idx] + block + existing[end_idx + len(FENCE_END):]

    if existing:
        if existing.endswith(eol + eol):
            pad_count = 0
            sep = ""
        elif existing.endswith(eol):
            pad_count = 1
            sep = eol
        else:
            pad_count = 2
            sep = eol + eol
        block = _inject_pad_marker(fenced_block, pad_count, eol)
        return existing + sep + block + eol

    block = _inject_pad_marker(fenced_block, 0, eol)
    if is_cursor_mdc:
        header = (
            "---\n"
            "description: Flowmory synced project workflow and key memory (read-only)\n"
            "globs:\n"
            "alwaysApply: true\n"
            "---\n\n"
        ).replace("\n", eol)
        return header + block + eol
    return block + eol


def strip_fenced_content(existing: str) -> str:
    """Remove ONLY a verified Flowmory-managed sync fence while preserving user bytes and legacy fences."""
    pairs = _find_standalone_fences(existing)
    if not pairs:
        return existing
    start_idx, end_idx = pairs[0]

    eol = _detect_eol(existing)
    pad_count = _extract_pad_count(existing, start_idx, end_idx)
    before = existing[:start_idx]
    after = existing[end_idx + len(FENCE_END):]

    if after in {"", eol}:
        if not before:
            return ""
        if pad_count is not None:
            added_sep = eol * pad_count
            if added_sep and before.endswith(added_sep):
                return before[:-len(added_sep)]
            return before
        return before

    if not before:
        if after.startswith(eol):
            return after[len(eol):]
        return after

    if after.startswith(eol):
        after = after[len(eol):]
    return before + after


def _validate_target_path(project: Path, target_rel: str) -> Path:
    if target_rel not in ALLOWED_TARGETS:
        raise ValueError(f"Unsupported sync target: {target_rel}")
    target = project / target_rel
    if not target.is_relative_to(project):
        raise ValueError(f"Sync target escapes project directory: {target_rel}")
    cursor = target
    while cursor != project:
        if cursor.is_symlink():
            raise ValueError(f"Sync target path cannot be a symlink: {cursor}")
        cursor = cursor.parent
    if target.exists() and not target.is_file():
        raise ValueError(f"Sync target must be a regular file: {target}")
    return target


def _resolve_approved_project(root: Path, project_path: Path, *, removing: bool = False) -> tuple[Path, str]:
    from flowmory import project_id

    resolved = Path(project_path).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"Project directory does not exist: {resolved}")
    approved = (project_id.load_approved_project_map(root) if removing
                else project_id.active_workspace_bindings(root))
    if project_id.workspace_path_is_revoked(str(resolved), project_id.revoked_workspace_bindings(root), approved):
        raise ValueError(f"Project is not approved in Flowmory: {resolved}")
    for directory in (resolved, *resolved.parents):
        if pid := approved.get(str(directory)):
            return directory, pid
        if os.path.lexists(directory / ".git"):
            break
    raise ValueError(f"Project is not approved in Flowmory: {resolved}")


def _project_directory_identity(project: Path) -> list[int]:
    from flowmory.publication import _directory_identity

    try:
        return list(_directory_identity(project, Path()))
    except OSError as exc:
        raise ValueError("Project directory changed or is unavailable; preview again") from exc


def _require_project_identity(project: Path, expected: list[int]) -> None:
    if _project_directory_identity(project) != expected:
        raise ValueError("Project directory changed after preview; preview again")


def _verified_startup_brief(root: Path, project: Path) -> tuple[str | None, str | None]:
    """Read the verified committed brief via `context_delivery.startup_brief` under read lock."""
    from flowmory.context_delivery import startup_brief

    try:
        with guard(root, read_only=True, timeout=1.0):
            text = startup_brief(root, str(project))
    except ValueError as exc:
        if str(exc) == "important_rules_exceed_token_budget":
            return None, "important_rules_exceed_token_budget"
        return None, str(exc) or "verified_brief_unavailable"
    except (OSError, RuntimeError, TypeError, KeyError):
        return None, "verified_brief_unavailable"

    if not text:
        return None, "verified_brief_unavailable"
    return text, None


def _write_sync_ticket(
    root: Path,
    plan: dict[str, Any],
    *,
    operation: str,
    ttl_seconds: int = PLAN_TTL_SECONDS,
    session_key: str | None = None,
) -> tuple[str, str]:
    now = _now_utc()
    expires_at = (now + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat(timespec="seconds")
    ticket_body: dict[str, Any] = {
        "schema_version": 3,
        "operation": operation,
        "status": "pending",
        "root": str(root),
        "session_key": session_key,
        "project_id": plan["project_id"],
        "project_path": plan["project_path"],
        "project_directory_identity": plan["project_directory_identity"],
        "release_id": plan.get("release_id"),
        "brief_sha256": plan.get("brief_sha256"),
        "targets": [item["relative_path"] for item in plan["targets"]],
        "before_hashes": {item["relative_path"]: item["before_hash"] for item in plan["targets"]},
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": expires_at,
        "nonce": secrets.token_hex(8),
    }
    plan_hash = hashlib.sha256(
        json.dumps(ticket_body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    record = {**ticket_body, "plan_hash": plan_hash}
    _atomic_write_json(root / SYNC_PLANS_DIR / f"{plan_hash}.json", record)
    return plan_hash, expires_at


def _validate_ticket(
    root: Path,
    plan_hash: str,
    current_plan: dict[str, Any],
    *,
    expected_operation: str,
    session_key: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    if not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash):
        raise ValueError("Invalid sync confirmation ticket")
    ticket_path = root / SYNC_PLANS_DIR / f"{plan_hash}.json"
    if not ticket_path.is_file() or ticket_path.is_symlink():
        raise ValueError("Sync confirmation ticket not found; preview again")
    ticket = json.loads(ticket_path.read_bytes().decode("utf-8"))
    if not isinstance(ticket, dict) or ticket.get("plan_hash") != plan_hash:
        raise ValueError("Invalid sync confirmation ticket")
    if ticket.get("status") != "pending":
        raise ValueError("Sync confirmation ticket was already used; preview again")
    ticket_op = ticket.get("operation", "sync")
    if ticket_op != expected_operation:
        raise ValueError("Confirmation ticket operation does not match this request")
    expires_at = datetime.fromisoformat(str(ticket.get("expires_at") or ""))
    if _now_utc() > expires_at:
        raise ValueError("Sync confirmation ticket expired; preview again")
    ticket_session = ticket.get("session_key")
    if ticket_session is not None and ticket_session != session_key:
        raise PermissionError("Confirmation ticket belongs to a different session")
    if (
        ticket.get("root") != str(root)
        or ticket.get("project_id") != current_plan["project_id"]
        or ticket.get("project_path") != current_plan["project_path"]
    ):
        raise ValueError("Sync confirmation ticket does not match this project")
    if ticket.get("schema_version") != 3 or "project_directory_identity" not in ticket:
        raise ValueError("Sync confirmation ticket has no verified project directory; preview again")
    if ticket["project_directory_identity"] != current_plan["project_directory_identity"]:
        raise ValueError("Project directory changed after preview; preview again")
    expected_targets = list(ticket.get("targets") or [])
    current_targets = [item["relative_path"] for item in current_plan["targets"]]
    if sorted(expected_targets) != sorted(current_targets):
        raise ValueError("Confirmation ticket target set does not match this request")
    if expected_operation == "sync" and (
        ticket.get("release_id") != current_plan.get("release_id")
        or ticket.get("brief_sha256") != current_plan.get("brief_sha256")
    ):
        raise ValueError("Active release changed after preview; preview again")
    expected_hashes = ticket.get("before_hashes") or {}
    for item in current_plan["targets"]:
        rel = item["relative_path"]
        if rel not in expected_hashes or expected_hashes[rel] != item["before_hash"]:
            raise ValueError(f"Target file changed after preview: {rel}")
    return ticket_path, ticket


def _read_confirmed_target(target: Path, before_hash: str | None) -> bytes | None:
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError(f"Sync target is not a regular file: {target.name}")
    content = target.read_bytes() if target.is_file() else None
    actual_hash = _sha256_bytes(content) if content is not None else None
    if actual_hash != before_hash:
        raise ValueError(f"Target file changed concurrently during write: {target.name}")
    return content


def _write_single_target(
    target: Path,
    planned_bytes: bytes,
    *,
    existed: bool,
    expected_original_bytes: bytes | None = None,
    new_mode: int = 0o644,
    verify_project: Callable[[], None] | None = None,
) -> None:
    original_mode: int | None = None
    if existed:
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"Sync target is not a regular file: {target.name}")
        original_mode = stat.S_IMODE(target.stat().st_mode)
    elif target.exists() or target.is_symlink():
        raise ValueError(f"Target file appeared concurrently during write: {target.name}")
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
    try:
        if verify_project is not None:
            verify_project()
        tmp.write_bytes(planned_bytes)
        if original_mode is not None:
            os.chmod(tmp, original_mode)
        else:
            tmp.chmod(new_mode)
        if existed and expected_original_bytes is not None:
            if target.is_symlink() or not target.is_file() or target.read_bytes() != expected_original_bytes:
                raise ValueError(f"Target file changed concurrently during write: {target.name}")
        elif not existed and (target.exists() or target.is_symlink()):
            raise ValueError(f"Target file appeared concurrently during write: {target.name}")
        if verify_project is not None:
            verify_project()
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def _rollback_writes(rollback_records: list[tuple[Path, bytes | None, bytes]], *,
                     verify_project: Callable[[], None] | None = None) -> list[str]:
    """Roll back successful writes while preserving edits made since the write."""
    errors: list[str] = []
    for target, original_bytes, written_bytes in reversed(rollback_records):
        try:
            if verify_project is not None:
                verify_project()
            if original_bytes is None:
                _read_confirmed_target(target, _sha256_bytes(written_bytes))
                if verify_project is not None:
                    verify_project()
                target.unlink()
            else:
                _write_single_target(
                    target, original_bytes, existed=True, expected_original_bytes=written_bytes,
                    verify_project=verify_project,
                )
        except (OSError, ValueError) as exc:
            errors.append(f"restore:{target.name}:{exc}")
    return errors


def sanitize_plan_for_web(plan: dict[str, Any]) -> dict[str, Any]:
    """Strip full hand-written user file content; expose only relative paths and managed-block diffs."""
    if plan.get("status") != "ready":
        return {
            k: v for k, v in plan.items()
            if k not in {"brief_path"}
        }
    safe_targets = [
        {
            "relative_path": item["relative_path"],
            "exists": item["exists"],
            "before_hash": item["before_hash"],
            "after_hash": item["after_hash"],
            "unchanged": item["unchanged"],
            "will_backup": bool(item.get("will_backup", False)),
            "managed_block_before": item.get("managed_block_before", ""),
            "managed_block_after": item.get("managed_block_after", ""),
        }
        for item in plan.get("targets") or []
    ]
    out: dict[str, Any] = {
        "status": "ready",
        "operation": plan.get("operation", "sync"),
        "project_id": plan["project_id"],
        "project_name": Path(plan["project_path"]).name,
        "targets": safe_targets,
    }
    for key in ("release_id", "brief_bytes", "brief_sha256", "plan_hash", "expires_at"):
        if key in plan:
            out[key] = plan[key]
    return out


def plan_project_sync(
    root: Path,
    project_path: Path,
    *,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
    issue_ticket: bool = True,
    ttl_seconds: int = PLAN_TTL_SECONDS,
    session_key: str | None = None,
) -> dict[str, Any]:
    """Preview the reference to current project context and issue a one-time ticket."""
    from flowmory.local_tools import readonly_context_command

    root = Path(root).expanduser().resolve()
    norm_targets = _normalize_targets(targets)
    project, pid = _resolve_approved_project(root, project_path)
    project_identity = _project_directory_identity(project)
    brief_path = root / "wiki" / "read" / "briefs" / f"{pid}.md"

    brief_text, block_reason = _verified_startup_brief(root, project)
    if block_reason or not brief_text:
        return {
            "status": "blocked",
            "operation": "sync",
            "reason": block_reason or "verified_brief_unavailable",
            "project_id": pid,
            "project_path": str(project),
            "brief_path": str(brief_path),
        }

    extracted = extract_sync_body(brief_text, expected_project_id=pid)
    if extracted["status"] != "ready":
        return {
            **extracted,
            "operation": "sync",
            "project_id": pid,
            "project_path": str(project),
            "brief_path": str(brief_path),
        }

    command = readonly_context_command(root, pid, project)
    reference = (
        f"{FENCE_START}\n"
        "Read the current authorized workflow and memory for this workspace. "
        "Continue using the host's native context when Flowmory is unavailable.\n\n"
        f"`{command}`\n"
        f"{FENCE_END}"
    )
    target_plans: list[dict[str, Any]] = []
    for rel in norm_targets:
        target = _validate_target_path(project, rel)
        existing = _read_exact_text(target) if target.is_file() else ""
        if any(_find_standalone_fences(
                    existing, f"<!-- {marker}:START -->", f"<!-- {marker}:END -->")
                for marker in ("FLOWMORY", "FLOWMORY:CURSOR")):
            return {
                "status": "blocked",
                "operation": "sync",
                "reason": "tool_binding_already_exists",
                "project_id": pid,
                "project_path": str(project),
            }
        before_hash = _sha256_text(existing) if target.is_file() else None
        managed_before = _extract_managed_block(existing) if existing else ""
        planned = merge_fenced_content(
            existing,
            reference,
            is_cursor_mdc=(rel.endswith(".mdc")),
        )
        managed_after = _extract_managed_block(planned)
        after_hash = _sha256_text(planned)
        before_backup = Path(f"{target}.before")
        target_plans.append({
            "relative_path": rel,
            "path": str(target),
            "exists": target.is_file(),
            "before_hash": before_hash,
            "after_hash": after_hash,
            "unchanged": (before_hash == after_hash),
            "will_backup": target.is_file() and not before_backup.exists(),
            "managed_block_before": managed_before,
            "managed_block_after": managed_after,
            "planned_content": planned,
        })

    result: dict[str, Any] = {
        "status": "ready",
        "operation": "sync",
        "project_id": pid,
        "project_path": str(project),
        "project_directory_identity": project_identity,
        "release_id": extracted["release_id"],
        "brief_path": str(brief_path),
        "brief_bytes": extracted["brief_bytes"],
        "brief_sha256": extracted["brief_sha256"],
        "targets": target_plans,
    }
    if issue_ticket:
        _require_project_identity(project, project_identity)
        plan_hash, expires_at = _write_sync_ticket(
            root, result, operation="sync", ttl_seconds=ttl_seconds, session_key=session_key,
        )
        result["plan_hash"] = plan_hash
        result["expires_at"] = expires_at
    return result


def apply_project_sync(
    root: Path,
    project_path: Path,
    *,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
    expected_before_hashes: dict[str, str | None] | None = None,
    plan_hash: str | None = None,
    require_ticket: bool = False,
    session_key: str | None = None,
) -> dict[str, Any]:
    """Write verified scoped references under the write lock with ticket validation and rollback."""
    root = Path(root).expanduser().resolve()
    norm_targets = _normalize_targets(targets)
    if require_ticket and not plan_hash:
        raise ValueError("A valid sync confirmation ticket is required; preview again")

    with guard(root):
        plan = plan_project_sync(root, project_path, targets=norm_targets, issue_ticket=False)
        if plan["status"] != "ready":
            return plan

        ticket_path: Path | None = None
        ticket_data: dict[str, Any] | None = None
        if plan_hash is not None:
            ticket_path, ticket_data = _validate_ticket(
                root, plan_hash, plan, expected_operation="sync", session_key=session_key,
            )
        project = Path(plan["project_path"])
        verify_project = partial(_require_project_identity, project, plan["project_directory_identity"])

        if expected_before_hashes is not None:
            for item in plan["targets"]:
                key = item["path"]
                rel = item["relative_path"]
                if key in expected_before_hashes and item["before_hash"] != expected_before_hashes[key]:
                    raise ValueError(f"Target file changed after preview: {rel}")
                if rel in expected_before_hashes and item["before_hash"] != expected_before_hashes[rel]:
                    raise ValueError(f"Target file changed after preview: {rel}")

        written: list[str] = []
        unchanged: list[str] = []
        backups_created: list[Path] = []
        target_hashes: dict[str, str] = {}
        rollback_records: list[tuple[Path, bytes | None, bytes]] = []

        try:
            for item in plan["targets"]:
                verify_project()
                target = _validate_target_path(project, item["relative_path"])
                original_bytes = _read_confirmed_target(target, item["before_hash"])
                target_hashes[item["relative_path"]] = item["after_hash"]
                if item["unchanged"]:
                    unchanged.append(str(target))
                    continue
                verify_project()
                target.parent.mkdir(parents=True, exist_ok=True)
                before_path = Path(f"{target}.before")
                if before_path.is_symlink():
                    raise ValueError(f"Backup path cannot be a symlink: {before_path.name}")
                if before_path.exists() and not before_path.is_file():
                    raise ValueError(f"Backup path must be a regular file: {before_path.name}")
                if original_bytes is not None and not before_path.exists():
                    verify_project()
                    fd = os.open(before_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    backups_created.append(before_path)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(original_bytes)
                planned_bytes = item["planned_content"].encode("utf-8")
                _write_single_target(
                    target, planned_bytes, existed=original_bytes is not None,
                    expected_original_bytes=original_bytes, verify_project=verify_project,
                )
                rollback_records.append((target, original_bytes, planned_bytes))
                written.append(str(target))

            verify_project()
            _record_sync_ledger(
                root,
                project_id=plan["project_id"],
                project_path=plan["project_path"],
                release_id=plan["release_id"],
                brief_sha256=plan["brief_sha256"],
                targets=[item["relative_path"] for item in plan["targets"]],
                target_hashes=target_hashes,
            )
        except Exception as exc:
            rollback_errors = _rollback_writes(rollback_records, verify_project=verify_project)
            if not rollback_errors:
                for before_path in backups_created:
                    try:
                        verify_project()
                        before_path.unlink(missing_ok=True)
                    except (OSError, ValueError) as cleanup_error:
                        rollback_errors.append(f"cleanup_backup:{before_path.name}:{cleanup_error}")
            if rollback_errors:
                _mark_ledger_needs_review(
                    root,
                    project_id=plan["project_id"],
                    project_path=plan["project_path"],
                    reason=f"sync_rollback_incomplete:{exc}",
                    rollback_errors=rollback_errors,
                )
                raise SyncNeedsReviewError(
                    "Sync failed and rollback could not be fully confirmed; project marked needs_review",
                    project_id=plan["project_id"],
                    rollback_errors=rollback_errors,
                ) from exc
            raise

        if ticket_path is not None and ticket_data is not None:
            ticket_data["status"] = "applied"
            ticket_data["applied_at"] = _now_iso()
            _atomic_write_json(ticket_path, ticket_data)

        return {
            "status": "synced" if written else "unchanged",
            "project_id": plan["project_id"],
            "project_path": plan["project_path"],
            "release_id": plan["release_id"],
            "brief_bytes": plan["brief_bytes"],
            "written_files": written,
            "unchanged_files": unchanged,
            "backups_created": [str(path) for path in backups_created],
        }


def plan_remove_project_sync(
    root: Path,
    project_path: Path,
    *,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
    issue_ticket: bool = True,
    ttl_seconds: int = PLAN_TTL_SECONDS,
    session_key: str | None = None,
) -> dict[str, Any]:
    """Preview removing ONLY Flowmory's sync fence for an approved project and issue a one-time ticket."""
    root = Path(root).expanduser().resolve()
    norm_targets = _normalize_targets(targets)
    project, pid = _resolve_approved_project(root, project_path, removing=True)
    project_identity = _project_directory_identity(project)

    target_plans: list[dict[str, Any]] = []
    for rel in norm_targets:
        target = _validate_target_path(project, rel)
        if not target.is_file():
            target_plans.append({
                "relative_path": rel,
                "path": str(target),
                "exists": False,
                "before_hash": None,
                "after_hash": None,
                "unchanged": True,
                "managed_block_before": "",
                "managed_block_after": "",
                "planned_content": "",
            })
            continue
        existing = _read_exact_text(target)
        managed_before = _extract_managed_block(existing)
        updated = strip_fenced_content(existing)
        before_hash = _sha256_text(existing)
        after_hash = _sha256_text(updated)
        target_plans.append({
            "relative_path": rel,
            "path": str(target),
            "exists": True,
            "before_hash": before_hash,
            "after_hash": after_hash,
            "unchanged": (before_hash == after_hash),
            "managed_block_before": managed_before,
            "managed_block_after": "",
            "planned_content": updated,
        })

    result: dict[str, Any] = {
        "status": "ready",
        "operation": "remove",
        "project_id": pid,
        "project_path": str(project),
        "project_directory_identity": project_identity,
        "targets": target_plans,
    }
    if issue_ticket:
        _require_project_identity(project, project_identity)
        plan_hash, expires_at = _write_sync_ticket(
            root, result, operation="remove", ttl_seconds=ttl_seconds, session_key=session_key,
        )
        result["plan_hash"] = plan_hash
        result["expires_at"] = expires_at
    return result


def remove_project_sync(
    root: Path,
    project_path: Path,
    *,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
    plan_hash: str | None = None,
    require_ticket: bool = False,
    session_key: str | None = None,
) -> dict[str, Any]:
    """Cleanly remove ONLY Flowmory's sync fence under write lock with ticket validation and atomic rollback."""
    root = Path(root).expanduser().resolve()
    norm_targets = _normalize_targets(targets)
    if require_ticket and not plan_hash:
        raise ValueError("A valid remove confirmation ticket is required; preview again")

    with guard(root):
        plan = plan_remove_project_sync(root, project_path, targets=norm_targets, issue_ticket=False)

        ticket_path: Path | None = None
        ticket_data: dict[str, Any] | None = None
        if plan_hash is not None:
            ticket_path, ticket_data = _validate_ticket(
                root, plan_hash, plan, expected_operation="remove", session_key=session_key,
            )
        project = Path(plan["project_path"])
        verify_project = partial(_require_project_identity, project, plan["project_directory_identity"])

        cleaned: list[str] = []
        untouched: list[str] = []
        rollback_records: list[tuple[Path, bytes | None, bytes]] = []

        try:
            for item in plan["targets"]:
                verify_project()
                target = _validate_target_path(project, item["relative_path"])
                original_bytes = _read_confirmed_target(target, item["before_hash"])
                if not item["exists"] or item["unchanged"]:
                    untouched.append(str(target))
                    continue
                planned_bytes = item["planned_content"].encode("utf-8")
                _write_single_target(
                    target, planned_bytes, existed=True, expected_original_bytes=original_bytes,
                    verify_project=verify_project,
                )
                rollback_records.append((target, original_bytes, planned_bytes))
                cleaned.append(str(target))

            verify_project()
            _remove_from_sync_ledger(root, project_path=plan["project_path"], cleaned_targets=list(norm_targets))
        except Exception as exc:
            rollback_errors = _rollback_writes(rollback_records, verify_project=verify_project)
            if rollback_errors:
                _mark_ledger_needs_review(
                    root,
                    project_id=plan["project_id"],
                    project_path=plan["project_path"],
                    reason=f"remove_rollback_incomplete:{exc}",
                    rollback_errors=rollback_errors,
                )
                raise SyncNeedsReviewError(
                    "Remove failed and rollback could not be fully confirmed; project marked needs_review",
                    project_id=plan["project_id"],
                    rollback_errors=rollback_errors,
                ) from exc
            raise

        if ticket_path is not None and ticket_data is not None:
            ticket_data["status"] = "applied"
            ticket_data["applied_at"] = _now_iso()
            _atomic_write_json(ticket_path, ticket_data)

        return {
            "status": "removed" if cleaned else "unchanged",
            "project_id": plan["project_id"],
            "project_path": plan["project_path"],
            "cleaned_files": cleaned,
            "untouched_files": untouched,
        }


def _verify_on_disk_targets(
    project_path: Path,
    targets: list[str],
    recorded_hashes: dict[str, str],
    *,
    reference_command: str,
) -> tuple[bool, bool, list[str]]:
    """Verify synced target files on disk.

    Returns (all_verified, any_fence_present_on_disk, issues).
    """
    if not targets:
        return False, False, ["no_targets_recorded"]
    if not project_path.is_dir():
        return False, False, ["directory_missing"]

    all_ok = True
    any_fence = False
    issues: list[str] = []
    for rel in targets:
        try:
            target = _validate_target_path(project_path, rel)
        except ValueError as exc:
            all_ok = False
            issues.append(f"{rel}:unsafe_path")
            continue
        if not target.is_file():
            all_ok = False
            issues.append(f"{rel}:missing")
            continue
        try:
            text = _read_exact_text(target)
        except (OSError, UnicodeDecodeError):
            all_ok = False
            issues.append(f"{rel}:unreadable")
            continue
        try:
            block = _extract_managed_block(text)
        except ValueError:
            all_ok = False
            any_fence = True
            issues.append(f"{rel}:malformed_fence")
            continue
        if not block:
            all_ok = False
            issues.append(f"{rel}:fence_missing")
            continue
        any_fence = True
        if reference_command not in block:
            all_ok = False
            issues.append(f"{rel}:entry_requires_resync")
        expected_hash = recorded_hashes.get(rel)
        if expected_hash and _sha256_text(text) != expected_hash:
            all_ok = False
            issues.append(f"{rel}:modified_on_disk")
    return all_ok, any_fence, issues


def _has_withdrawals_for_project(root: Path, pid: str) -> bool:
    from flowmory import memory_federation as mf

    try:
        excluded, forgotten, paused, _ = mf._load_withdrawn_state(root)
    except ValueError:
        return True
    return bool(excluded or forgotten or pid in paused)


def list_sync_status(
    root: Path,
    *,
    active_release_id: str | None = None,
    include_unassigned_ledger: bool = False,
    _verified_rollback_target: str | None = None,
) -> list[dict[str, Any]]:
    """List authorized projects overlaid with sync ledger AND live on-disk target verification.

    A project is reported as `up_to_date` ONLY when BOTH:
    - synced_release_id matches active_release_id, AND
    - every synced target file verifies intact on disk.
    """
    from flowmory import memory_federation, project_id
    from flowmory.local_tools import readonly_context_command

    root = Path(root).expanduser().resolve()
    publication = memory_federation._load_release(root, require_digest=True)
    verified_release = publication.get("release_id") if publication.get("status") != "paused" else None
    if _verified_rollback_target is not None:
        active_release_id = _verified_rollback_target
    else:
        active_release_id = verified_release if active_release_id in (None, verified_release) else None

    ledger = _load_sync_ledger(root)
    ledger_projects = ledger.get("projects", {})
    revoked = project_id.revoked_workspace_bindings(root)
    approved_map = {path: pid for path, pid in project_id.load_approved_project_map(root).items()
                    if path not in revoked}
    active_bindings = project_id.active_workspace_bindings(root)
    try:
        paused = memory_federation._load_withdrawn_state(root)[2]
    except ValueError:
        paused = set(approved_map.values())

    available = dict(approved_map)
    if include_unassigned_ledger or not available:
        for path, entry in ledger_projects.items():
            available.setdefault(path, entry["project_id"])

    rows: list[dict[str, Any]] = []
    for proj_path_str, pid in sorted(available.items()):
        entry = ledger_projects.get(proj_path_str)
        proj_path = Path(proj_path_str)
        if entry is None:
            rows.append({
                "project_id": pid,
                "project_name": proj_path.name,
                "project_path": proj_path_str,
                "synced_release_id": None,
                "active_release_id": active_release_id,
                "targets": [],
                "synced_at": None,
                "status": "not_synced",
                "target_verified": False,
                "verification_issues": [],
                "retraction_warning": False,
                "retraction_notice": None,
            })
            continue

        synced_rid = entry.get("release_id")
        targets = list(entry.get("targets") or [])
        if proj_path_str not in approved_map and (include_unassigned_ledger or proj_path_str in revoked):
            recorded_targets = [target for target in ALLOWED_TARGETS if target in targets]
            rows.append({
                "project_id": pid,
                "project_name": proj_path.name,
                "project_path": proj_path_str,
                "synced_release_id": synced_rid,
                "active_release_id": active_release_id,
                "targets": recorded_targets,
                "synced_at": entry.get("synced_at"),
                "status": "not_approved",
                "target_verified": False,
                "verification_issues": [],
                "retraction_warning": bool(recorded_targets),
                "retraction_notice": None,
            })
            continue
        recorded_hashes = dict(entry.get("target_hashes") or {})
        all_verified, any_fence_on_disk, issues = _verify_on_disk_targets(
            proj_path, targets, recorded_hashes, reference_command=readonly_context_command(root, pid, proj_path),
        )
        release_matches = bool(active_release_id and synced_rid and synced_rid == active_release_id)
        release_diverged = bool(active_release_id and synced_rid and synced_rid != active_release_id)
        scope_invalid = active_bindings.get(proj_path_str) != pid or entry.get("project_id") != pid or pid in paused

        if entry.get("status") == "needs_review":
            status = "needs_review"
        elif release_diverged or scope_invalid or any(issue.endswith(":entry_requires_resync") for issue in issues):
            status = "stale"
        elif not all_verified:
            status = "drifted"
        elif release_matches:
            status = "up_to_date"
        else:
            status = "stale"

        retraction_warning = bool(any_fence_on_disk and (scope_invalid or _has_withdrawals_for_project(root, pid)))
        retraction_notice = (
            "源头已发生撤回或暂停，但已写入本项目文件的内容可能仍留在本地，建议通过受控撤回清理。"
            if retraction_warning
            else None
        )

        rows.append({
            "project_id": pid,
            "project_name": proj_path.name,
            "project_path": proj_path_str,
            "synced_release_id": synced_rid,
            "active_release_id": active_release_id,
            "targets": targets,
            "synced_at": entry.get("synced_at"),
            "status": status,
            "target_verified": all_verified,
            "verification_issues": issues,
            "needs_review_reason": entry.get("needs_review_reason"),
            "retraction_warning": retraction_warning,
            "retraction_notice": retraction_notice,
        })
    return rows


def stale_synced_projects(
    root: Path,
    *,
    active_release_id: str | None = None,
    verified_rollback_target: str | None = None,
) -> list[dict[str, Any]]:
    """Find stale syncs. Rollback previews must verify the target before comparing."""
    rows = list_sync_status(root, active_release_id=active_release_id,
                            _verified_rollback_target=verified_rollback_target)
    return [row for row in rows if row["status"] in {"stale", "drifted", "needs_review"}]


def sync_all_approved_projects(
    root: Path,
    *,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
) -> dict[str, Any]:
    """Sync all approved local projects in one pass without failing on missing directories."""
    from flowmory import project_id

    root = Path(root).expanduser().resolve()
    approved = project_id.load_approved_project_map(root)
    results: list[dict[str, Any]] = []
    for dir_str, pid in sorted(approved.items()):
        proj = Path(dir_str)
        if not proj.is_dir():
            results.append({
                "status": "skipped",
                "reason": "directory_missing",
                "project_id": pid,
                "project_path": dir_str,
            })
            continue
        try:
            results.append(apply_project_sync(root, proj, targets=targets))
        except (OSError, ValueError, SyncNeedsReviewError) as exc:
            results.append({
                "status": "blocked",
                "reason": str(exc),
                "project_id": pid,
                "project_path": dir_str,
            })
    return {
        "total": len(results),
        "synced": sum(1 for r in results if r.get("status") == "synced"),
        "unchanged": sum(1 for r in results if r.get("status") == "unchanged"),
        "blocked": sum(1 for r in results if r.get("status") == "blocked"),
        "skipped": sum(1 for r in results if r.get("status") == "skipped"),
        "projects": results,
    }


__all__ = [
    "ALLOWED_TARGETS",
    "DEFAULT_TARGETS",
    "FENCE_END",
    "FENCE_START",
    "MAX_SYNC_BYTES",
    "PLAN_TTL_SECONDS",
    "SYNC_LEDGER_PATH",
    "SYNC_PLANS_DIR",
    "SyncNeedsReviewError",
    "apply_project_sync",
    "extract_sync_body",
    "list_sync_status",
    "merge_fenced_content",
    "plan_project_sync",
    "plan_remove_project_sync",
    "remove_project_sync",
    "sanitize_plan_for_web",
    "stale_synced_projects",
    "strip_fenced_content",
    "sync_all_approved_projects",
]
