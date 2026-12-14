"""Compile captured native references and admitted memory into one release.

Native files remain source evidence. This module creates a derived,
versioned view instead of copying one tool's files over another tool's files.
The deterministic resolver is always available; an optional LLM may enrich
candidate analysis elsewhere, but it is never allowed to invent evidence.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import uuid4

from markdown_it.common.utils import unescapeAll

from flowmory import project_id
from flowmory.analysis import MARKDOWN, _is_escaped
from flowmory.native_markdown import _markdown_blocks
from flowmory.federation_resolve import _choose_group as _choose_group
from flowmory.federation_resolve import _claim_id as _claim_id
from flowmory.federation_resolve import _group_claims as _group_claims
from flowmory.federation_resolve import _claim_topic as _claim_topic
from flowmory.federation_resolve import _proposition as _proposition
from flowmory.runtime_lock import runtime_locked, runtime_read_locked
from flowmory.user_scope import ensure_user_scope

FEDERATION_DIR = Path("state/federation")
CLAIMS_PATH = FEDERATION_DIR / "claims.json"
RELEASE_PATH = FEDERATION_DIR / "release.json"
RELEASES_DIR = FEDERATION_DIR / "releases"
ARCHIVE_DIR = FEDERATION_DIR / "archive"
STAGING_DIR = FEDERATION_DIR / ".staging"
COLD_ARCHIVE_DIR = FEDERATION_DIR / "cold-archives"
PUBLISHED_MANIFEST_PATH = FEDERATION_DIR / "published-view-manifest.json"
STATE_DIR = Path("state")
NATIVE_CAPTURE_PATH = STATE_DIR / "native-capture.json"
WITHDRAWN_LEDGER_PATH = STATE_DIR / "local-withdrawn-ledger.json"
RENDER_VERSION = 12
UNIFIED_PAGE = Path("wiki/unified/workflow-memory.md")
CONFLICT_PAGE = Path("wiki/unified/conflicts.md")
READ_DIR = Path("wiki/read")
READ_INDEX = READ_DIR / "index.md"
READ_MEMORY = READ_DIR / "memory.md"
READ_WORKFLOW = READ_DIR / "workflow.md"
READ_PROJECTS_DIR = READ_DIR / "projects"
READ_BRIEFS_DIR = READ_DIR / "briefs"
BRIEF_MAX_BYTES = 4096

# Legacy source priorities only select a representative for equivalent claims;
# they neither limit source coverage nor resolve conflicting assertions.
# GLOBAL.md remains human maintained and is never overwritten by this compiler.
SOURCE_PRIORITY = {"opencode": 120, "codex": 110}
CLAIM_MAX_CHARS = 600
STALE_GRACE_DAYS = 14
PROJECT_SHORT_PAGE_TARGET_BUDGET = 2000


class NavigationIntegrityError(ValueError):
    """Raised when rendered page navigation intervals mismatch actual text boundaries."""


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def normalize_statement(value: str) -> str:
    from flowmory.federation_resolve import normalize_statement as normalize
    return normalize(value)


def _safe_json_write(root: Path, relative: Path, payload: Any) -> None:
    """Write only the two owned mutable JSON outputs through checked descriptors."""
    from flowmory import publication

    relative = Path(relative)
    if relative not in {NATIVE_CAPTURE_PATH, PUBLISHED_MANIFEST_PATH}:
        raise ValueError('JSON destination is outside the federation write boundary')
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    publication._write_bytes(root, relative, encoded)


def _load_withdrawn_state(root: Path) -> tuple[dict[str, str], set[str], set[str], dict[str, dict[str, Any]]]:
    """Return (excluded_paths, forgotten_event_ids, paused_projects, file_revisions).

    Raise ValueError if a withdrawal ledger exists (or is a symlink) and cannot be
    verified so corrupted ledgers are never silently treated as empty.
    """
    excluded: dict[str, str] = {}
    forgotten: set[str] = set()
    paused_projects: set[str] = set()
    file_revisions: dict[str, dict[str, Any]] = {}

    cap_path = root / NATIVE_CAPTURE_PATH
    if cap_path.is_symlink():
        raise ValueError("Native capture state cannot be a symlink")
    if cap_path.exists():
        if not cap_path.is_file():
            raise ValueError("Native capture state is not a regular file")
        try:
            cdata = json.loads(cap_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Native capture state is corrupted or unreadable") from exc
        if not isinstance(cdata, dict):
            raise ValueError("Native capture state must be a JSON object")
        excl = cdata.get("excluded_paths")
        if excl is not None:
            if not isinstance(excl, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in excl.items()):
                raise ValueError("Native capture excluded_paths is invalid")
            excluded.update(excl)
        revs = cdata.get("file_revisions")
        if revs is not None:
            if not isinstance(revs, dict):
                raise ValueError("Native capture file_revisions is invalid")
            file_revisions.update(revs)

    ledger_path = root / WITHDRAWN_LEDGER_PATH
    if ledger_path.is_symlink():
        raise ValueError("Withdrawal ledger cannot be a symlink")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError("Withdrawal ledger is not a regular file")
        try:
            ldata = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Withdrawal ledger is corrupted or unreadable") from exc
        if not isinstance(ldata, dict):
            raise ValueError("Withdrawal ledger must be a JSON object")
        lexcl = ldata.get("excluded_paths")
        if lexcl is not None:
            if not isinstance(lexcl, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in lexcl.items()):
                raise ValueError("Withdrawal ledger excluded_paths is invalid")
            excluded.update(lexcl)
        lforgotten = ldata.get("forgotten_event_ids")
        if lforgotten is not None:
            if not isinstance(lforgotten, list) or any(not isinstance(x, str) or not x.strip() for x in lforgotten):
                raise ValueError("Withdrawal ledger forgotten_event_ids is invalid")
            forgotten.update(str(x) for x in lforgotten)
        lpaused = ldata.get("paused_projects")
        if lpaused is not None:
            if not isinstance(lpaused, list) or any(not isinstance(x, str) or not x.strip() for x in lpaused):
                raise ValueError("Withdrawal ledger paused_projects is invalid")
            paused_projects.update(str(x) for x in lpaused)

    return excluded, forgotten, paused_projects, file_revisions


def record_native_capture(
    root: Path,
    snapshot_rel_path: str,
    file_sha256: str,
    *,
    slot_hash: str = "",
    owner_id: str | None = None,
) -> str:
    """Record single-file snapshot revision in state/native-capture.json."""
    root = root.resolve()
    capture_file = root / NATIVE_CAPTURE_PATH
    from flowmory import publication

    # Reject linked metadata ancestors before owner initialization can write.
    os.close(publication._directory(root, NATIVE_CAPTURE_PATH.parent, create=True))
    owner = ensure_user_scope(root, owner_id=owner_id, create=True)
    norm_path = snapshot_rel_path.replace("\\", "/")

    data = {
        "schema_version": 2,
        "owner_id": owner,
        "capture_id": uuid4().hex,
        "file_hashes": {},
        "file_revisions": {},
        "slot_paths": {},
        "excluded_paths": {},
    }
    if capture_file.is_file():
        try:
            loaded = json.loads(capture_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except Exception:
            pass

    file_hashes = data.setdefault("file_hashes", {})
    file_revisions = data.setdefault("file_revisions", {})
    slot_paths = data.setdefault("slot_paths", {})

    file_hashes[norm_path] = file_sha256
    if slot_hash:
        paths = slot_paths.setdefault(slot_hash, [])
        if norm_path not in paths:
            paths.append(norm_path)

    rev_record = file_revisions.get(norm_path)
    if not isinstance(rev_record, dict):
        new_rev_id = f"rev-{uuid4().hex[:16]}"
        file_revisions[norm_path] = {
            "current_revision_id": new_rev_id,
            "current_sha256": file_sha256,
            "parent_revision_id": None,
            "history": [
                {"revision_id": new_rev_id, "sha256": file_sha256, "parent_revision_id": None}
            ],
        }
        current_rev = new_rev_id
    else:
        current_rev = rev_record.get("current_revision_id", "")
        current_sha = rev_record.get("current_sha256", "")
        if current_sha == file_sha256 and current_rev:
            pass
        else:
            new_rev_id = f"rev-{uuid4().hex[:16]}"
            history = list(rev_record.get("history") or [])
            history.append({
                "revision_id": new_rev_id,
                "sha256": file_sha256,
                "parent_revision_id": current_rev or None,
            })
            rev_record["parent_revision_id"] = current_rev or None
            rev_record["current_revision_id"] = new_rev_id
            rev_record["current_sha256"] = file_sha256
            rev_record["history"] = history
            current_rev = new_rev_id

    _safe_json_write(root, NATIVE_CAPTURE_PATH, data)
    return current_rev


def _strip_html_comments_preserve_lines(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Strip HTML comments outside code fences and inline backticks, preserving newline count."""
    lines = text.splitlines(keepends=True)
    out_lines: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    in_fence: str | None = None
    in_comment = False
    comment_start_line = 0

    for line_idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if re.match(r"^(?:`{3,}|~{3,})", stripped):
            marker = stripped[:3]
            if in_fence == marker:
                in_fence = None
            elif in_fence is None and not in_comment:
                in_fence = marker
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue

        if in_comment:
            end_idx = line.find("-->")
            if end_idx != -1:
                in_comment = False
                replaced = " " * (end_idx + 3) + line[end_idx + 3:]
                out_lines.append(replaced)
            else:
                out_lines.append("\n" if line.endswith("\n") else "")
            continue

        line_buf: list[str] = []
        i = 0
        in_inline = False
        while i < len(line):
            if line[i] == "`":
                in_inline = not in_inline
                line_buf.append(line[i])
                i += 1
                continue
            if not in_inline and line[i:i + 4] == "<!--":
                end_idx = line.find("-->", i + 4)
                if end_idx != -1:
                    length = end_idx + 3 - i
                    line_buf.append(" " * length)
                    i = end_idx + 3
                    continue
                else:
                    in_comment = True
                    comment_start_line = line_idx
                    length = len(line) - i
                    if line.endswith("\n"):
                        line_buf.append(" " * (length - 1) + "\n")
                    else:
                        line_buf.append(" " * length)
                    break
            line_buf.append(line[i])
            i += 1
        out_lines.append("".join(line_buf))

    if in_comment:
        diagnostics.append({"reason": "unclosed_html_comment", "start_line": comment_start_line})

    return "".join(out_lines), diagnostics


def _snapshot_label(path: Path) -> str:
    return path.stem.lower()


def _subject(statement: str) -> str:
    clean = normalize_statement(statement)
    if ":" in clean:
        return clean.split(":", 1)[0][:120]
    words = clean.split()
    return " ".join(words[:8])




_GLOBAL_SECTIONS = {"user preferences", "user profile", "general tips", "用户偏好", "偏好", "用户画像"}
_GLOBAL_SOURCES = {"agents", "global", "user-profile", "patterns"}


def _date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    compact = re.match(r"^(\d{4})(\d{2})(\d{2})(?:-|$)", value)
    if compact:
        value = "-".join(compact.groups())
    match = re.search(r"\d{4}-\d{2}-\d{2}(?:T\d{2}(?::|-)\d{2}(?::|-)\d{2}(?:Z|[+-]\d{2}:\d{2})?)?", value)
    if not match:
        return None
    try:
        date_text = match.group().replace("Z", "+00:00")
        if "T" in date_text:
            day, clock = date_text.split("T", 1)
            date_text = day + "T" + re.sub(r"^(\d{2})-(\d{2})-(\d{2})", r"\1:\2:\3", clock)
        parsed = datetime.fromisoformat(date_text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed > datetime.now(timezone.utc):
            return None
        return parsed.isoformat(timespec="seconds")
    except ValueError:
        return None


def _name(value: str) -> str:
    return re.sub(r"[^\w]+", " ", normalize_statement(value)).strip().casefold()


def _mentions(value: str, name: str) -> bool:
    return bool(name and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", _name(value)))




def _scope_for(
    metadata: dict[str, str], headings: list[str], statement: str,
    path: Path, projects: dict[str, str], root: Path | None = None,
) -> dict[str, Any]:
    project_path = metadata.get("project_path")
    applies = metadata.get("applies_to", "")
    cwd = re.search(r"\bcwd=(.+?)(?:;|$)", applies)
    if cwd:
        project_path = cwd[1].strip().strip("`\"'")
    path_heading = next((heading.strip("` ") for heading in reversed(headings)
                         if heading.strip("` ").startswith(("/", "~/"))), None)
    project_path = project_path or path_heading
    native_path = project_path and any(part in {".codex", ".config", ".agents"}
                                       for part in Path(project_path).parts)
    if project_path and not native_path:
        project_path = os.path.abspath(os.path.normpath(os.path.expanduser(project_path)))
    else:
        project_path = None
    explicit_id = metadata.get("project_id")
    if explicit_ids := metadata.get("project_ids"):
        ids = [value.strip(" []\"'") for value in explicit_ids.split(",") if value.strip(" []\"'")]
        if ids:
            return {"scope": ids, "project_ids": ids, "project_path": project_path}
    explicit_scope = metadata.get("scope", "").strip(" []\"'")
    if explicit_scope not in {"", "global", "unknown", "project", "cross-project"}:
        ids = [value.strip(" \"'") for value in explicit_scope.split(",")]
        if all(value in projects.values() or re.fullmatch(r"(?:git(?:-ws)?|local|adhoc|shared)-[\da-f]{16}", value) for value in ids):
            return {"scope": ids, "project_ids": ids, "project_path": project_path}
    if explicit_id:
        return {"scope": [explicit_id], "project_ids": [explicit_id], "project_path": project_path}
    if project_path:
        approved = project_id.load_approved_project_map(root) if root is not None else projects
        # Approval maps already contain locally established canonical keys.
        # Declared native paths are data: never stat, resolve aliases or run Git.
        candidates = [(key, value) for key, value in approved.items()
                      if Path(project_path).is_relative_to(Path(key))]
        pid = max(candidates, key=lambda row: len(Path(row[0]).parts))[1] if candidates else None
        if pid:
            return {"scope": [pid], "project_ids": [pid], "project_path": project_path,
                    "project_name": Path(project_path).name}
        return {"scope": "unknown", "project_ids": [], "project_path": project_path,
                "project_name": Path(project_path).name}
    identity_heading = next((heading for heading in reversed(headings)
                             if re.match(r"(?:Task Group|Project|项目):", heading, re.I)), None)
    identity = metadata.get("project") or (identity_heading.split(":", 1)[1].strip() if identity_heading else "")
    authorized = project_id.load_approved_project_map(root) if root is not None else projects
    named = {pid for project, pid in authorized.items()
             if _mentions(identity, _name(Path(project).name))}
    if len(named) == 1:
        pid = next(iter(named))
        matched_path = next(project for project, value in authorized.items() if value == pid)
        return {"scope": [pid], "project_ids": [pid], "project_path": matched_path,
                "project_name": Path(matched_path).name}
    if identity or path_heading:
        return {"scope": "unknown", "project_ids": [], "project_name": identity or path_heading}
    if explicit_scope in {"unknown", "project", "cross-project"}:
        return {"scope": "unknown", "project_ids": []}
    global_source = path.stem.lower() in _GLOBAL_SOURCES
    global_section = any(heading.lower() in _GLOBAL_SECTIONS for heading in headings)
    return {"scope": "global" if explicit_scope == "global" or global_source or global_section else "unknown",
            "project_ids": []}


def _identity(claim: dict[str, Any]) -> str:
    from flowmory.federation_resolve import _identity as identity
    return identity(claim)


def _extract_claims(root: Path, tool: str) -> list[dict[str, Any]]:
    from flowmory.privacy import SECRET_PATTERNS

    current = root / "raw" / "tool-snapshots" / tool / "current"
    if not current.is_dir():
        return []
    projects = project_id.load_project_map(root)
    excluded_paths, _forgotten, _paused, file_revisions = _load_withdrawn_state(root)
    claims: list[dict[str, Any]] = []
    for path in sorted(current.rglob("*")):
        if not path.is_file() or path.is_symlink() or not (
            path.suffix.lower() in {".md", ".mdc", ".txt"}
            or path.name.casefold() in {"agents", "claude", "gemini", "memory", "traerules", ".traerules"}
        ):
            continue
        # Skip pure navigation index files (e.g. memory_summary.md with only link references)
        if path.name.lower() in {"memory_summary.md"}:
            bullets = [line.strip() for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip().startswith("- ")]
            if bullets and all(re.match(r"^-\s*(?:\[.+?\]\(.+?\)|`[^`]+`|\b(?:rollout_path|cwd|updated_at)=)", b) for b in bullets):
                continue
        try:
            rel_snapshot = path.relative_to(root).as_posix()
        except ValueError:
            rel_snapshot = str(path)
        if rel_snapshot in excluded_paths or str(path) in excluded_paths:
            continue
        rev_info = file_revisions.get(rel_snapshot) if isinstance(file_revisions, dict) else None
        rev_id = rev_info.get("current_revision_id") if isinstance(rev_info, dict) else None
        parent_rev_id = rev_info.get("parent_revision_id") if isinstance(rev_info, dict) else None
        rev_chain = [
            str(h.get("revision_id"))
            for h in (rev_info.get("history") or [])
            if isinstance(h, dict) and h.get("revision_id")
        ] if isinstance(rev_info, dict) else ([rev_id] if rev_id else [])
        try:
            from flowmory.backup import _read_snapshot_file

            source_bytes = _read_snapshot_file(path)
            source_sha256 = hashlib.sha256(source_bytes).hexdigest()
            text = source_bytes.decode("utf-8")
            from flowmory.dual_docs import is_flowmory_owned_text
            if "<!-- FLOWMORY-COMPANION:OWNED -->" in text or is_flowmory_owned_text(text):
                continue
            if any(pattern.search(text) for _, pattern in SECRET_PATTERNS):
                continue
            from flowmory.native_sources import without_read_pointers

            try:
                text = without_read_pointers(text)
            except ValueError:
                continue
            captured_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
        except OSError:
            continue
        claims.extend(_document_claims(
            root, tool, path, text, source_sha256, captured_at, projects,
            revision=(rev_id, parent_rev_id, rev_chain),
        ))
    return claims


def _document_claims(
    root: Path, tool: str, path: Path, text: str, source_sha256: str,
    captured_at: str, projects: dict[str, str], *,
    revision: tuple[str | None, str | None, Iterable[str]] = (None, None, ()),
    explicit_scope: dict[str, Any] | None = None,
    source_role: str = "",
) -> list[dict[str, Any]]:
    from flowmory.native_markdown import (
        _codex_v2_rollout_preamble, _combine_native_workflows, _project_memory_blocks,
    )
    from flowmory.native_workflow_blocks import adapt_native_workflow_blocks
    from flowmory.federation_resolve import claim_delivery_role, claim_evidence_kind

    rev_id, parent_rev_id, rev_chain = revision
    preamble: dict[str, str] = {}
    source_format = ""
    if tool == "codex":
        parts = path.parts
        if "memories_v2-rollout_summaries" in parts or (
            "memories_v2" in parts and "rollout_summaries" in parts
        ):
            source_format = "codex-v2-rollout"
            text, preamble = _codex_v2_rollout_preamble(text)
            cwd = preamble.get("cwd", "").strip("`\"' ")
            approved = project_id.load_approved_project_map(root)
            pid = approved.get(cwd)
            explicit_scope = {"scope": [pid] if pid else "unknown", "project_ids": [pid] if pid else []}
        elif path.name == "memories_v2-memory_summary.md" or (
            "memories_v2" in parts and path.name == "memory_summary.md"
        ):
            source_format = "codex-v2-summary"
    entries = []
    blocks = adapt_native_workflow_blocks(tool, path, _markdown_blocks(text))
    if path.name in {"DECISIONS.md", "VERIFY.md"}:
        blocks = list(_project_memory_blocks(blocks, path.name))
    for block in blocks:
        statement = re.sub(r"\s+", " ", block["text"]).strip()
        if re.search(r"\b(?:rollout_path|cwd|updated_at)=", statement):
            continue
        sections = block["sections"]
        headings = [section["heading"] for section in sections if section["heading"]]
        metadata = {**preamble, **{key: value for section in sections for key, value in section["metadata"].items()}}
        for forbidden in ("source_role", "source_relative_path"):
            metadata.pop(forbidden, None)
        native_workflow = block.get("native_workflow")
        if native_workflow and not block.get("native_conditional_rule"):
            metadata["type"] = "observation"
        original_kind = str(metadata.get('type', '')).strip().casefold()
        advisory = original_kind in {'proposal', 'suggestion', 'report', 'observation', 'history',
                                     'task-record', 'repost', 'quotation', 'receipt'}
        if (record_kind := block.get("record_kind")) and not advisory:
            metadata["type"] = record_kind
        events = [event for section in sections for event in section["events"]]
        task_ids = re.findall(r"\[Task\s+(\d+)\]", statement, re.I)
        if task_ids:
            events = [event for section in sections for task_id in task_ids
                      for event in section["tasks"].get(task_id, {}).get("events", [])]
        dates = {key: _date(metadata.get(key) or metadata.get(key + "_at")) for key in ("asserted", "verified")}
        for annotation in re.finditer(r"\[(asserted|verified):\s*([^\]]+)\]", statement, re.I):
            dates[annotation[1].lower()] = _date(annotation[2])
        statement = re.sub(r"\s*\[(?:asserted|verified):[^\]]+\]", "", statement, flags=re.I).strip()
        supersedes = metadata.get("supersedes")
        if relations := re.findall(r"\[supersedes:\s*([^\]]+)\]", statement, re.I):
            supersedes = ",".join(([supersedes] if supersedes else []) + relations)
            statement = re.sub(r"\s*\[supersedes:[^\]]+\]", "", statement, flags=re.I).strip()
        asserted_at = dates["asserted"]
        document_at = block.get("document_at") or _date(metadata.get("date") or metadata.get("updated") or metadata.get("updated_at"))
        document_at = document_at or _date(path.stem)
        verified_at = dates["verified"]
        observed_at = verified_at or asserted_at or document_at
        if source_format == "codex-v2-summary" and explicit_scope is None:
            approved = project_id.load_approved_project_map(root)
            declared_path = metadata.get("project_path") or metadata.get("cwd")
            declared_path = declared_path or next((h.strip("` ") for h in reversed(headings)
                                                  if h.strip("` ").startswith("/")), None)
            pid = approved.get(declared_path)
            if any(h.casefold() in _GLOBAL_SECTIONS for h in headings):
                scope = {"scope": "global", "project_ids": []}
            else:
                scope = {"scope": [pid] if pid else "unknown", "project_ids": [pid] if pid else []}
        else:
            scope = explicit_scope or _scope_for(metadata, headings, statement, path, projects, root=root)
        subject = _subject(statement)
        if not any(character.isalnum() for character in statement):
            continue
        directive = bool(re.search(r"\b(?:use|always|never|must|do not|prefer|user|workflow|policy)\b|用户|偏好|规则|必须|不得", " ".join(headings) + " " + statement, re.I))
        claim: dict[str, Any] = {
            "statement": statement, "normalized": normalize_statement(statement), "subject": subject,
            "tool": tool, "priority": SOURCE_PRIORITY.get(tool, 100), "source_path": str(path),
            "source_label": _snapshot_label(path), "line": block["line"], "end_line": block["end_line"],
            "source_sha256": source_sha256,
            "section": headings, "format": block["format"], "table": block.get("table"),
            "source_metadata": metadata, "source_events": events, **scope,
            "captured_at": captured_at, "document_at": document_at, "asserted_at": asserted_at,
            "observed_at": observed_at, "verified_at": verified_at,
            "date_basis": "verified" if verified_at else "asserted" if asserted_at else "document" if document_at else "unknown",
            "kind": record_kind or ("workflow" if native_workflow and not block.get("native_conditional_rule")
                                    else "directive" if directive else "reference"),
            "dated_observation": "report" in path.stem.lower() or metadata.get("type") in {"report", "observation"},
            "status": "observed", "supersedes": supersedes, "evidence": [str(path)],
            "authority": "native-reference", "auxiliary": True,
        }
        if source_role in {"rule", "memory", "template"}:
            claim["source_role"] = source_role
        if source_format:
            claim["source_format"] = source_format
        if rev_id:
            claim["revision_id"] = rev_id
            claim["parent_revision_id"] = parent_rev_id
            claim["revision_chain"] = rev_chain
        # Native adapters preserve actual steps and step-bound skill references.
        applies_meta = metadata.get("applies_to", "")
        if reuse_m := re.search(r"\breuse_rule=([^;]+)", applies_meta):
            claim["preconditions"] = reuse_m.group(1).strip()
        if native_workflow:
            claim.update(native_workflow)
        from flowmory.native_markdown import decision_fields
        from flowmory.federation_resolve import claim_is_proposal
        fields = decision_fields(headings, metadata)
        if advisory or claim_is_proposal(claim) or source_format == 'codex-v2-rollout':
            claim['delivery_role'] = 'history'
        elif fields:
            if source_role in {'rule', 'memory'} and not claim['dated_observation']:
                claim.update(fields)
                if fields.get('decision_key') and fields['decision_state'] == 'active':
                    claim['source_metadata'] = {**metadata, 'type': 'decision'}
                    claim['kind'] = 'decision'
            elif fields['decision_state'] == 'unresolved':
                claim.update(decision_state='unresolved', delivery_role='history')
            else:
                claim['delivery_role'] = 'history'
        claim["delivery_role"] = claim_delivery_role(claim)
        claim["evidence_kind"] = claim_evidence_kind(claim)
        identity = _identity(claim)
        if claim["evidence_kind"] != "observation":
            identity += "\n" + claim["evidence_kind"]
        claim["claim_id"] = _claim_id(subject, statement, identity)
        entries.append((block, claim))
    return _combine_native_workflows(entries)


def _current_collection(root: Path) -> dict[str, Any]:
    from flowmory import collection

    try:
        payload = collection.load(root)
        health = collection._health(root)
        if (payload.get("config_sha256") == collection._inputs_digest(root, collection._config(root))
                and health.get("status") in {"ok", "degraded"}
                and health.get("release_id") == payload.get("release_id")):
            return payload
    except (OSError, ValueError):
        pass
    return {}


def _collection_claims(root: Path, payload: dict[str, Any]) -> list[dict[str, Any]]:
    healthy = {source["id"] for source in payload.get("sources", []) if source["state"] == "ok"}
    claims = []
    for item in _filter_collection_items(root, payload).get("items", []):
        if item["category"] == "skills" or item["scope"] not in {"global", "project", "unscoped"}:
            continue  # Skills and task-scoped sources use the collection's scoped views.
        project = item.get("project_id")
        scope = {"scope": [project] if project else "global", "project_ids": [project] if project else []}
        for origin in item["provenance"]:
            if origin["source_id"] not in healthy:
                continue
            path = Path(origin["path"])
            unscoped = item["scope"] == "unscoped"
            if unscoped and not (origin["tool"] == "codex" and "memories_v2" in path.parts):
                continue
            for claim in _document_claims(root, origin["tool"], path, item["text"], origin["sha256"],
                                          _now(), {}, explicit_scope=None if unscoped else scope,
                                          source_role=origin.get("source_role", "rule" if item["category"] == "workflow" else "memory")):
                if claim.get("scope") == "unknown":
                    continue
                # Native paths are provenance only. The collector owns all source reads.
                claim.update(source_path="", evidence=[], source_type="collected-document",
                             required=bool(item.get("required")),
                             collection_release_id=payload["release_id"],
                             provenance=[{"tool": origin["tool"], "source_label": claim["source_label"],
                                          "line": claim["line"], "end_line": claim["end_line"],
                                          "source_sha256": origin["sha256"],
                                          "collection_item_id": item["id"], "source_id": origin["source_id"],
                                          "collection_release_id": payload["release_id"]}])
                if claim.get('decision_state'):
                    from flowmory.decision_state import digest
                    claim['decision_origin'] = digest([project, origin['tool'], origin['source_id'], origin['path']])
                if claim.get("workflow_steps"):
                    claim["kind"] = "workflow"
                claims.append(claim)
    return claims


def _source_tools(root: Path) -> list[str]:
    from flowmory.harvest import configured_source_groups
    from flowmory.tool_registry import ToolRegistry

    # Legacy snapshot members do not attest the native path they came from.
    if project_id.revoked_workspace_bindings(root):
        return []
    registry = ToolRegistry.load(root)
    configured = {group.key for group in configured_source_groups(root)}
    snapshots = root / "raw/tool-snapshots"
    if not snapshots.is_dir():
        return []
    tools = []
    for path in sorted(snapshots.iterdir()):
        definition = registry.resolve(path.name)
        if (path / "current").is_dir() and (
            definition.enabled if definition else path.name in configured
        ):
            tools.append(path.name)
    return tools


def _admitted_events(
    root: Path, *, owner_id: str, allow_restored_snapshot: bool = False,
) -> dict[str, tuple[Path, dict[str, Any]]]:
    from flowmory.project_memory import classify_event, load_processed_events
    from flowmory.stable_promotion import _active_event

    _excluded, forgotten_ids, _paused, _revs = _load_withdrawn_state(root)
    revoked_workspaces = project_id.revoked_workspace_bindings(root)
    active_workspaces = None
    candidates: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for path, event in load_processed_events(root):
        event_id = str(event.get("event_id") or "")
        if not event_id or event_id in forgotten_ids:
            continue
        event_project = str(event.get("project_id") or "")
        if revoked_workspaces or event_project.startswith("shared-"):
            if active_workspaces is None:
                active_workspaces = project_id.active_workspace_bindings(root)
            if project_id.workspace_path_is_revoked(event.get("project_path"), revoked_workspaces,
                                                     active_workspaces, evidence_project=event_project):
                continue
        candidates.setdefault(event_id, []).append((path, event))
    admitted = {}
    from flowmory.local_tools import restored_event_authorized

    restored_hashes: set[str] = set()
    restored_files: dict[str, str] = {}
    if allow_restored_snapshot:
        history = _restored_snapshot(root)
        restored_manifest = history['manifest'] if history else _active_restored_manifest(root)
        if restored_manifest:
            restored_files = restored_manifest.get('file_hashes', {})
            restored_hashes = {
                digest for rel, digest in restored_manifest.get("file_hashes", {}).items()
                if isinstance(rel, str) and rel.startswith("raw/events/processed/")
                and rel.endswith(".json") and isinstance(digest, str)
            }

    for event_id, matches in candidates.items():
        eligible = []
        for path, event in matches:
            expected_hash = restored_files.get(path.relative_to(root).as_posix())
            if expected_hash:
                try:
                    if hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash:
                        continue
                except OSError:
                    continue
            owner_matches = all(event.get(key) in (None, owner_id) for key in ("owner_id", "user_id"))
            restored = not owner_matches and restored_event_authorized(root, None, path)
            if not owner_matches and not restored and restored_hashes:
                try:
                    restored = hashlib.sha256(path.read_bytes()).hexdigest() in restored_hashes
                except OSError:
                    restored = False
            if owner_matches or restored:
                eligible.append((path, event))
        if len(eligible) == 1:
            path, event = eligible[0]
            if (event.get("project_id") and _active_event(event)
                    and classify_event(event).durability == "durable"):
                admitted[event_id] = (path, event)
    return admitted


def _admitted_claims(root: Path, *, owner_id: str, record_sources: set[tuple[str, str]] | None = None,
                     capture_sources: bool = True, allow_restored_snapshot: bool = False) -> list[dict[str, Any]]:
    from flowmory import memory_compiler as compiler
    from flowmory.privacy import redact_text
    from flowmory.project_memory import event_entry
    from flowmory.structured_candidates import CANDIDATES_DIR, build_workflow_records, load_accepted

    events = _admitted_events(root, owner_id=owner_id, allow_restored_snapshot=allow_restored_snapshot)
    events_by_path = {path: event for path, event in events.values()}
    source_hashes: dict[Path, str] = {}
    claims: list[dict[str, Any]] = []

    def claim(statement: str, ids: list[str], path: Path, *, kind: str,
              candidate_id: str = "", counter_ids: list[str] | None = None) -> dict[str, Any]:
        all_ids = list(dict.fromkeys([*ids, *(counter_ids or [])]))
        scope = sorted({str(events[eid][1]["project_id"]) for eid in all_ids})
        provenance = []
        for eid in all_ids:
            event_path, event = events[eid]
            origin = {"tool": str(event.get("tool") or "unknown"), "event_id": eid,
                      "source_path": str(event_path), "candidate_id": candidate_id,
                      "role": "support" if eid in ids else "counterevidence"}
            if isinstance(workspace := event.get("project_path"), str) and Path(workspace).is_absolute():
                origin.update(workspace_path=os.path.normpath(workspace), workspace_project_id=str(event["project_id"]))
            provenance.append(origin)
        result = {
            "statement": statement, "normalized": normalize_statement(statement),
            "subject": _subject(statement), "tool": provenance[0]["tool"],
            "priority": 90, "source_path": str(path), "source_label": kind,
            "line": 1, "end_line": 1, "section": [kind], "scope": scope,
            "kind": kind, "source_metadata": {}, "source_type": "admitted-memory",
            "captured_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
            "observed_at": None, "verified_at": None, "dated_observation": False,
            "evidence_ids": ids, "counterevidence_ids": counter_ids or [],
            "candidate_id": candidate_id, "provenance": provenance,
            "evidence": sorted({str(path), *(p["source_path"] for p in provenance)}),
            "authority": "reviewed-evidence" if candidate_id else "admitted-event",
            "auxiliary": True, "status": "observed",
        }
        from flowmory.backup import _read_snapshot_file
        from flowmory.source_access import allowed_source

        if capture_sources and allowed_source(root, str(path)) is not None:
            if path not in source_hashes:
                source_bytes = _read_snapshot_file(path)
                if path in events_by_path and json.loads(source_bytes) != events_by_path[path]:
                    raise ValueError("Source changed during publication")
                source_hashes[path] = hashlib.sha256(source_bytes).hexdigest()
            result["source_sha256"] = source_hashes[path]
        result["claim_id"] = _claim_id(kind, statement, _identity(result))
        return result

    for eid, (path, event) in events.items():
        _, entry = event_entry(event, evidence_path=str(path))
        result = claim(entry.text, [eid], path, kind="project-memory")
        # Keep the recall identity with the committed event projection. Product
        # search cannot read the original event to recover omitted metadata.
        for key in ("task_id", "session_id", "event_type"):
            if isinstance(value := event.get(key), str):
                result[key] = redact_text(value[:256])[0]
        if isinstance(timestamp := event.get("timestamp"), str):
            result["source_event_timestamp"] = timestamp[:64]
        result["source_metadata"]["topic"] = "event:" + eid
        claims.append(result)

    record_events = {eid: value for eid, value in events.items()
                     if record_sources is None or (eid, str(value[0].resolve())) in record_sources}
    for record in build_workflow_records(event for _, event in record_events.values()):
        ids = record["evidence_ids"]
        result = claim(record["goal"], ids, events[ids[0]][0], kind="workflow_record")
        result.update(record)
        result["context"] = "\n".join(
            f"{field}: " + "; ".join(record[field])
            for field in ("goals", "decisions", "changes", "verification", "risks", "open_questions")
            if record.get(field))
        result["source_metadata"]["topic"] = "workflow-record:" + record["record_id"]
        result["claim_id"] = _claim_id("workflow_record", json.dumps(record, sort_keys=True, ensure_ascii=False), _identity(result))
        claims.append(result)

    accepted: dict[str, dict[str, Any]] = {}
    for row in load_accepted(root):
        ids, counter = row.get("evidence_ids"), row.get("counterevidence_ids") or []
        if (not isinstance(ids, list) or not ids or not isinstance(counter, list)
                or any(not isinstance(eid, str) or eid not in events for eid in [*ids, *counter])):
            continue
        statement = str(row.get("outcome") or row.get("relationship") or "").strip()
        validation = compiler.Candidate(
            candidate_id=str(row.get("candidate_id") or ""), kind=row.get("kind", "summary"),
            claim=statement, scope=(), evidence_ids=tuple(ids), counterevidence_ids=tuple(counter),
            context=json.dumps(row, ensure_ascii=False),
        )
        if not compiler.validate_candidate(validation, known_event_ids=events)[0]:
            continue
        candidate_id = validation.candidate_id
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate_id):
            continue
        path = root / CANDIDATES_DIR / f"{candidate_id}.json"
        if not path.is_file() or path.parent != root / CANDIDATES_DIR:
            continue
        result = claim(statement, ids, path, kind=row["kind"],
                       candidate_id=candidate_id, counter_ids=counter)
        if row["kind"] == "workflow":
            fields = ("steps", "exceptions", "verification")
            if any(not isinstance(row.get(key), list) or any(not isinstance(s, str)
                   for s in row[key]) for key in fields):
                continue
            trigger = str(row.get("trigger") or "")
            canonical_trigger = re.sub(
                r"^\S+ records this workflow observation$", "", trigger, flags=re.I,
            )
            result.update(
                workflow_trigger=canonical_trigger or statement,
                workflow_steps=list(row.get("steps") or []),
                workflow_exceptions=list(row.get("exceptions") or []),
                workflow_verification=list(row.get("verification") or []),
            )
            result["normalized"] = json.dumps(
                [normalize_statement(statement), normalize_statement(canonical_trigger), result["workflow_steps"],
                 result["workflow_exceptions"], result["workflow_verification"]], sort_keys=True,
            )
            result["source_metadata"]["topic"] = "reviewed-workflow:" + str(
                row.get("semantic_topic") or normalize_statement(statement)
            )
            result["claim_id"] = _claim_id("workflow", result["normalized"], _identity(result))
        accepted[candidate_id] = result
        claims.append(result)

    for path in sorted((root / compiler.ANALYSIS_DIR).glob("*.json")):
        candidate = compiler.load_candidate(root, path.stem)
        if candidate is None or candidate.state != "accepted" or candidate.analysis_parent_id:
            continue
        ids = list(dict.fromkeys([*candidate.evidence_ids, *candidate.counterevidence_ids]))
        if (not candidate.evidence_ids or any(eid not in events for eid in ids)
                or not compiler.validate_candidate(candidate, known_event_ids=events)[0]
                or set(candidate.scope) != {str(events[eid][1]["project_id"]) for eid in ids}):
            continue
        if candidate.analysis_evidence_hash and candidate.analysis_evidence_hash != compiler._hash_evidence(
            compiler.sanitize_evidence([events[eid][1] for eid in ids])
        ):
            continue
        result = claim(candidate.claim, list(candidate.evidence_ids), path, kind=candidate.kind,
                       candidate_id=candidate.candidate_id, counter_ids=list(candidate.counterevidence_ids))
        result.update(context=candidate.context, uncertainty=candidate.uncertainty, validity=candidate.validity)
        if candidate.kind == "workflow":
            source = accepted.get(candidate.candidate_id)
            same_evidence = source and set(source["evidence_ids"]) == set(candidate.evidence_ids)
            for key in ("workflow_trigger", "workflow_steps", "workflow_exceptions", "workflow_verification"):
                result[key] = source[key] if same_evidence else ("" if key == "workflow_trigger" else [])
        claims.append(result)
    return claims




_CONTROLLED_TOPIC_PAIRS = [
    (r"端口|\bport\b", "port"),
    (r"分支|\bbranch\b", "branch"),
    (r"数据库|\bdatabase\b", "database"),
    (r"超时|\btimeout\b", "timeout"),
    (r"预算|\bbudget\b", "budget"),
]












_TARGET_STOP_WORDS = set("the a an old prior earlier historical current active new model plan note proposal language website public release direction for of is are by now this that daily".split())








def _current(claim: dict[str, Any], cutoff: datetime) -> bool:
    if claim.get("authority") == "restored-history":
        return True
    if claim.get("source_type") in {"admitted-memory", "collected-document", "local-decision"}:
        return True
    captured = _date(claim.get("captured_at") or claim.get("observed_at"))
    if not captured or datetime.fromisoformat(captured) < cutoff:
        return False
    if claim.get("dated_observation"):
        observed = _date(claim.get("observed_at"))
        return bool(observed and datetime.fromisoformat(observed) >= cutoff)
    return True


def _load_previous(root: Path) -> list[dict[str, Any]]:
    return _load_release(root).get("claims", [])


def _restored_snapshot(root: Path) -> dict[str, Any] | None:
    """Read the latest approved restore's immutable, manifest-bound history."""
    from flowmory.backup import _read_snapshot_file

    transactions = root / ".restore-transactions"
    if not transactions.is_dir() or transactions.is_symlink():
        return None
    receipts = []
    for transaction in transactions.iterdir():
        if transaction.is_symlink() or not re.fullmatch(r"rst_[0-9a-f]{16}", transaction.name):
            continue
        try:
            receipt = json.loads(_read_snapshot_file(transaction / "activation.json"))
            if (isinstance(receipt, dict) and receipt.get("approved") is True
                    and receipt.get("data_root") == str(root.resolve())
                    and isinstance(receipt.get("manifest", {}).get("file_hashes"), dict)):
                receipts.append((str(receipt.get("activated_at") or ""), transaction, receipt))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    if not receipts:
        return None
    _, transaction, receipt = max(receipts, key=lambda entry: entry[0])
    hashes = receipt["manifest"]["file_hashes"]
    try:
        relative = receipt.get("restored_release_path")
        source = transaction / "restored-release.json"
        if 'restored_release_path' not in receipt:
            pointer = json.loads(_read_snapshot_file(root / RELEASE_PATH))
            if (not isinstance(pointer, dict) or not isinstance(pointer.get('release_id'), str)
                    or not re.fullmatch(r'release-[A-Za-z0-9T-]+', pointer['release_id'])
                    or pointer.get('path') != str(RELEASES_DIR / f"{pointer['release_id']}.json")):
                return None
            current = json.loads(_read_snapshot_file(root / pointer['path']))
            reference = current.get("restored_snapshot") or {}
            if reference.get("restore_job_id") == transaction.name:
                relative = reference.get("release_path")
            elif hashes.get(str(RELEASE_PATH)) == hashlib.sha256(_read_snapshot_file(root / RELEASE_PATH)).hexdigest():
                relative = pointer.get("path")
            source = root / relative if isinstance(relative, str) else source
        payload = None
        if relative is not None:
            if not isinstance(relative, str) or not re.fullmatch(r"state/federation/releases/release-[A-Za-z0-9T-]+\.json", relative):
                return None
            raw = _read_snapshot_file(source)
            if hashlib.sha256(raw).hexdigest() != hashes.get(relative):
                return None
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not isinstance(payload.get("claims"), list):
                return None
        collected = None
        if "state/collection-portable.json" in hashes:
            raw = _read_snapshot_file(transaction / "restored-collection.json")
            if hashlib.sha256(raw).hexdigest() != hashes["state/collection-portable.json"]:
                return None
            collected = json.loads(raw)
        return {"restore_job_id": transaction.name, "release_path": relative,
                "manifest": receipt["manifest"], "payload": payload, "collection": collected}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _active_restored_manifest(
    root: Path, expected: Path | None = None, release_bytes: bytes | None = None,
) -> dict[str, Any] | None:
    """Return the approved activation manifest when the active release belongs to a restored snapshot."""
    tx_root = root / ".restore-transactions"
    if not tx_root.is_dir() or tx_root.is_symlink():
        return None
    rel_file = root / RELEASE_PATH
    if not rel_file.is_file() or rel_file.is_symlink():
        return None
    try:
        current_rel_sha = hashlib.sha256(rel_file.read_bytes()).hexdigest()
        if expected is None or release_bytes is None:
            pointer = json.loads(rel_file.read_text(encoding="utf-8"))
            if not isinstance(pointer, dict) or not isinstance(pointer.get("path"), str):
                return None
            expected = Path(pointer["path"])
            release_bytes = (root / expected).read_bytes()
        release_sha = hashlib.sha256(release_bytes).hexdigest()
    except (OSError, ValueError, TypeError):
        return None
    candidates: list[tuple[str, dict[str, Any]]] = []
    for tx_dir in tx_root.iterdir():
        if tx_dir.is_symlink():
            continue
        act_file = tx_dir / "activation.json"
        if not act_file.is_file() or act_file.is_symlink():
            continue
        try:
            receipt = json.loads(act_file.read_text(encoding="utf-8"))
            if (
                isinstance(receipt, dict)
                and receipt.get("approved") is True
                and receipt.get("data_root") == str(root.resolve())
                and isinstance(receipt.get("manifest"), dict)
                and isinstance(receipt["manifest"].get("file_hashes"), dict)
            ):
                hashes = receipt["manifest"]["file_hashes"]
                if (hashes.get(str(RELEASE_PATH)) == current_rel_sha
                        and hashes.get(str(expected)) == release_sha):
                    candidates.append((str(receipt.get("activated_at") or ""), receipt["manifest"]))
                elif receipt.get("rebuilt_release_id"):
                    rebuilt_expected = RELEASES_DIR / f"{receipt['rebuilt_release_id']}.json"
                    if (expected == rebuilt_expected
                            and receipt.get("rebuilt_release_sha256") == release_sha):
                        candidates.append((str(receipt.get("activated_at") or ""), receipt["manifest"]))
        except Exception:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _restored_release_authorized(root: Path, expected: Path, release_bytes: bytes) -> bool:
    """Check if the current release.json is part of an approved activated restore snapshot."""
    return _active_restored_manifest(root, expected, release_bytes) is not None


def _has_decision_history(root: Path) -> bool:
    """An unreadable pointer cannot erase prior native withdrawals."""
    from flowmory import decision_store

    try:
        data = decision_store.ledger(root)
        if decision_store.authority_log(root)['floor'] or os.path.lexists(root / CLAIMS_PATH):
            return True
        releases = root / RELEASES_DIR
        if os.path.lexists(releases) and (releases.is_symlink() or any(releases.iterdir())):
            return True
    except (OSError, ValueError):
        return True
    return bool(data.get('projects') or data.get('receipts'))


def _render_receipt_path(release, path):
    return RELEASES_DIR / release / 'render-recovery' / (path.name + '.json')


def _render_receipt(payload, path, raw, source_hash):
    return dict(schema=1, owner_id=payload['owner_id'], release_id=payload['release_id'],
                source_release_sha256=source_hash, path=str(path), original=payload['release_files'][str(path)],
                bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def _verified_render_recovery(root, payload, path, raw):
    """Old renderer output may contain wall time. Only a proven repair can replace it."""
    from flowmory import publication
    from flowmory.backup import _read_snapshot_file
    rid = payload['release_id']
    receipt_path = _render_receipt_path(rid, path)
    if not os.path.lexists(root / receipt_path):
        return False
    body, proven = publication.read_proven_release(root, rid, payload['owner_id'], allow_pending=True)
    receipt = json.loads(_read_snapshot_file(root / receipt_path, max_bytes=4096))
    from flowmory.decision_store import _token
    expected = _render_receipt(proven, path, raw, hashlib.sha256(body).hexdigest())
    return receipt == {**expected, 'confirmation': _token(root, ['render-recovery', expected], create=False)}


def _check_release_inventory(root, payload, files=None, *, missing=None):
    from flowmory.backup import _read_snapshot_file
    version = payload.get('renderer_version', 0)
    if (type(version) is not int or not 0 <= version <= RENDER_VERSION
            or type(payload.get('schema_version', 1)) is not int
            or payload.get('schema_version', 1) not in (1, 2)):
        raise ValueError('Unsupported memory release')
    if version < 10:
        return
    rid = payload['release_id']
    inventory = payload.get('release_files')
    required = {str(RELEASES_DIR / f'{rid}-{name}.md') for name in ('workflow', 'conflicts')}
    required.add(str(RELEASES_DIR / rid / 'skills.md'))
    if (payload.get('schema_version') != 2 or not isinstance(inventory, dict)
            or not required.issubset(inventory) or len(inventory) > 10000
            or not isinstance(payload.get('decision_guards'), dict)
            or not isinstance(payload.get('decision_stamp'), dict)):
        raise ValueError('Incomplete release inventory')
    for name, metadata in inventory.items():
        path = Path(name)
        if (path.is_absolute() or '..' in path.parts or path.as_posix() != name
                or (name not in required and not path.is_relative_to(RELEASES_DIR / rid))
                or not isinstance(metadata, dict)):
            raise ValueError('Invalid release file')
        if files is not None:
            if files.get(name, {}).get('sha256') != metadata.get('sha256'):
                raise ValueError('Staged release file mismatch')
        else:
            if missing is not None and name in required and not os.path.lexists(root / path):
                missing.add(path)
                continue
            raw = _read_snapshot_file(root / path)
            if len(raw) != metadata.get('bytes') or hashlib.sha256(raw).hexdigest() != metadata.get('sha256'):
                if name not in required or not _verified_render_recovery(root, payload, path, raw):
                    raise ValueError('Release file mismatch')


def _load_release(root: Path, *, owner_id: str | None = None, allow_pending: bool = False,
                  require_digest: bool = False) -> dict[str, Any]:
    owner_id = ensure_user_scope(root, owner_id=owner_id, create=False)
    from flowmory import publication
    if not allow_pending and publication.pending(root):
        return {"status": "paused", "claims": [], "reason": "publication_pending"}
    # Propagate corrupt withdrawal ledger errors rather than silently serving withdrawn data.
    _load_withdrawn_state(root)
    try:
        from flowmory.backup import _read_snapshot_file

        pointer = json.loads(_read_snapshot_file(root / RELEASE_PATH, max_bytes=64 * 1024))
        if not isinstance(pointer, dict):
            return {}
        if pointer.get("status") == "paused":
            return {"status": "paused", "claims": [], "release_id": pointer.get("release_id")}
        release_id = pointer["release_id"]
        if not re.fullmatch(r"release-[A-Za-z0-9T-]+", release_id):
            return {}
        expected = RELEASES_DIR / f"{release_id}.json"
        if pointer.get("path") != str(expected):
            return {}
        if require_digest and (pointer.get('schema_version') != 1 or not pointer.get('sha256')):
            return {}
        release_bytes = _read_snapshot_file(root / expected)
        if "sha256" in pointer and hashlib.sha256(release_bytes).hexdigest() != pointer["sha256"]:
            raise ValueError("Published release differs from its committed pointer")
        payload = json.loads(release_bytes)
        if (
            not isinstance(payload, dict)
            or payload.get("release_id") != release_id
            or not isinstance(payload.get("claims"), list)
            or not (root / RELEASES_DIR / f"{release_id}-workflow.md").is_file()
            or not (root / RELEASES_DIR / f"{release_id}-conflicts.md").is_file()
        ):
            return {}
        restored_manifest = _active_restored_manifest(root, expected, release_bytes)
        if not allow_pending:
            _check_release_inventory(root, payload)
            if restored_manifest is None and payload.get('renderer_version') == 9 and payload.get('decision_stamp'):
                return {'status': 'paused', 'reason': 'decision_release_outdated', 'claims': []}
        if payload.get("owner_id") not in (None, owner_id):
            if restored_manifest is None:
                raise PermissionError("Memory release belongs to a different user")
        if "read_projection" in pointer:
            reference = pointer["read_projection"]
            if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
                raise ValueError("Invalid restored read projection reference")
            projection_path = Path(reference["path"])
            if (projection_path.parent != RELEASES_DIR / release_id / "read-projections"
                    or not re.fullmatch(r"[a-f0-9]{32}\.json", projection_path.name)):
                raise ValueError("Invalid restored read projection path")
            projection_bytes = _read_snapshot_file(root / projection_path, max_bytes=4 * 1024 * 1024)
            if hashlib.sha256(projection_bytes).hexdigest() != reference["sha256"]:
                raise ValueError("Restored read projection hash mismatch")
            projection = json.loads(projection_bytes)
            required = {"schema_version", "owner_id", "release_id", "source_release_sha256",
                        "view_hashes", "central_contract", "canonical_source_selection"}
            if (not isinstance(projection, dict) or not required.issubset(projection)
                    or set(projection) - required - {"generated_at"}
                    or type(projection["schema_version"]) is not int or projection["schema_version"] != 1 or projection["owner_id"] != owner_id
                    or projection["release_id"] != release_id
                    or projection["source_release_sha256"] != hashlib.sha256(release_bytes).hexdigest()):
                raise ValueError("Restored read projection identity mismatch")
            contract = projection["central_contract"]
            if contract is not None and (
                not isinstance(contract, dict) or not isinstance(contract.get("text"), str)
                or len(contract["text"].encode()) > 256 * 1024
                or hashlib.sha256(contract["text"].encode()).hexdigest() != contract.get("sha256")
            ):
                raise ValueError("Invalid restored canonical contract")
            if projection["canonical_source_selection"] is not None and not isinstance(projection["canonical_source_selection"], str):
                raise ValueError("Invalid restored canonical source selection")
            payload = {**payload, **{key: projection[key] for key in
                                    ("view_hashes", "central_contract", "canonical_source_selection")}}
        if not allow_pending and restored_manifest is None and "view_hashes" in payload:
            hashes = payload["view_hashes"]
            if not isinstance(hashes, dict) or len(hashes) > 10000:
                raise ValueError("Invalid publication view inventory")
            for name, digest in hashes.items():
                path = Path(name)
                if (path.is_absolute() or ".." in path.parts
                        or path.parts[:2] not in {("wiki", "read"), ("wiki", "unified")}
                        or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                        or hashlib.sha256(_read_snapshot_file(root / path)).hexdigest() != digest):
                    raise ValueError("Published view differs from its committed version")
        if not allow_pending and restored_manifest is None:
            from flowmory.decision_store import assert_current
            from flowmory.collection import _health
            health = _health(root)
            if payload.get('collection_release_id') and health.get('status') not in {
                    'not_started', 'ok', 'degraded', 'pending'}:
                return {"status": "paused", "reason": "decision_source_unavailable", "claims": []}
            try:
                assert_current(root, payload)
            except ValueError as exc:
                reason = 'decision_history_outdated' if str(exc) == 'decision_history_outdated' else 'decision_release_outdated'
                return {"status": "paused", "reason": reason, "claims": []}
            if payload.get("decision_stamp") and restored_manifest is None:
                proof = publication._release_proof(pointer, owner_id)
                if not proof or _read_snapshot_file(root / proof[0]) != proof[1]:
                    return {"status": "paused", "reason": "publication_unproven", "claims": []}
        return _filter_release(root, payload, restored_snapshot=restored_manifest is not None)
    except PermissionError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _filter_release(root: Path, payload: dict[str, Any], *, restored_snapshot: bool = False) -> dict[str, Any]:
    claims = payload["claims"]
    if restored_snapshot:
        # The activation receipt proves archive identity, not live decisions.
        # Decisions travel through decisions-review.json and explicit import.
        claims = [row for row in claims if isinstance(row, dict)
                  and not row.get('decision_state') and row.get('source_type') != 'local-decision']
    history = _restored_snapshot(root)
    history_claims = {c['claim_id']: c for c in (history.get('payload') or {}).get('claims', [])
                      if isinstance(c, dict) and c.get('claim_id')} if history else {}
    claims = [c for c in claims if isinstance(c, dict) and (restored_snapshot or c.get('authority') != 'restored-history' or (
        history is not None and c.get('restored_from', {}).get('restore_job_id') == history['restore_job_id']
        and (c.get('source_type') == 'admitted-memory' or (
            c.get('claim_id') in history_claims
            and c.get('statement') == history_claims[c['claim_id']].get('statement')
        ))
    ))]
    payload = {**payload, 'claims': claims}
    def collection_versions(claim: dict) -> set[str]:
        versions = {claim["collection_release_id"]} if claim.get("collection_release_id") else set()
        for key in ("provenance", "support_provenance", "superseded_provenance"):
            versions.update(p["collection_release_id"] for p in claim.get(key) or []
                            if isinstance(p, dict) and p.get("collection_release_id"))
        return versions

    if any(collection_versions(c) for c in claims if isinstance(c, dict)):
        from flowmory.collection import _restored_collection

        # Only this federation payload's immutable dependency is active. Do
        # not follow collection/current while a new fusion is being prepared.
        from flowmory import collection

        committed_version = payload.get("collection_release_id")
        allowed_versions = set()
        committed_items = set()
        committed_authorized = False
        if committed_version:
            try:
                committed = collection.load(root, release_id=committed_version)
                if collection.publication_allowed(root, payload, committed, collection._config(root)):
                    allowed_versions.add(committed_version)
                    committed_authorized = True
                    committed_items = {item['id'] for item in _filter_collection_items(root, committed)['items']}
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if restored_snapshot:
            for c in claims:
                if isinstance(c, dict):
                    allowed_versions.update(collection_versions(c))
        historical_collection = _restored_collection(root)
        historical_items = {item['id'] for item in historical_collection['items']} if historical_collection else None
        payload = {**payload, "claims": [c for c in claims if isinstance(c, dict)
                    and (not restored_snapshot or historical_items is None or all(
                        p.get('collection_item_id') in historical_items
                        for p in c.get('provenance', []) if p.get('collection_item_id')
                    )) and (collection_versions(c) <= allowed_versions or (
                        c.get('authority') == 'restored-history'
                        and history is not None
                        and c.get('restored_from', {}).get('restore_job_id') == history['restore_job_id']
                        and c.get('claim_id') in history_claims
                        and c.get('statement') == history_claims[c['claim_id']].get('statement')
                        and (historical_items is None or all(
                            p.get('collection_item_id') in historical_items
                            for p in c.get('provenance', []) if p.get('collection_item_id')
                        ))
                    ))]}
        # Collected claims deliberately contain identity references rather than
        # native paths. Resolve those identities against the authorized frozen
        # dependency, including every support/retirement provenance variant.
        # Paths remain in the snapshot; none are added to returned claims.
        def collection_authorized(claim):
            references = [origin for key in ('provenance', 'support_provenance', 'superseded_provenance')
                          for origin in claim.get(key) or [] if isinstance(origin, dict)
                          and (origin.get('collection_item_id') or origin.get('collection_release_id'))]
            if not references:
                return not collection_versions(claim)
            historical = restored_snapshot or claim.get('authority') == 'restored-history'
            for origin in references:
                version = origin.get('collection_release_id') or claim.get('collection_release_id')
                item_id = origin.get('collection_item_id')
                if version == committed_version and committed_authorized:
                    if item_id not in committed_items:
                        return False
                elif not historical or historical_items is None or item_id not in historical_items:
                    return False
            return True
        payload = {**payload, 'claims': [claim for claim in payload['claims'] if collection_authorized(claim)]}
    return _filter_withdrawals(root, payload)



def _filter_collection_items(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Apply live withdrawals to frozen item origins without rereading sources."""
    originals = payload.get('items', [])
    projected = []
    for index, item in enumerate(originals):
        origins = [{**origin, 'source_path': origin.get('path')}
                   for origin in item.get('provenance', [])]
        resource_paths = []
        for origin in origins:
            source = origin.get('source_path')
            if not isinstance(source, str) or not Path(source).is_absolute():
                continue
            for resource in item.get('resources') or []:
                if not isinstance(resource, dict):
                    continue
                relative = resource.get('path')
                if (resource.get('status') not in {'captured', 'redacted'} or not isinstance(relative, str)
                        or not relative or Path(relative).is_absolute() or '..' in Path(relative).parts):
                    continue
                # The frozen closure is already bounded by its capturer. Use
                # only lexical local identities here, never resolve/open a source.
                resource_paths.append(str(Path(source).parent / relative))
        projected.append({**item, '_withdrawal_index': index, 'provenance': origins,
                          'evidence': [*(item.get('evidence') or []), *resource_paths]})
    admitted = {item['_withdrawal_index'] for item in
                _filter_withdrawals(root, {'claims': projected})['claims']}
    return {**payload, 'items': [item for index, item in enumerate(originals) if index in admitted]}


def _workspace_evidence_path(root: Path, source: Any) -> Path | None:
    if not isinstance(source, str) or not source:
        return None
    path = Path(source)
    if '..' in path.parts or path.suffix != '.json':
        return None
    processed = Path('raw/events/processed')
    if path.is_relative_to(root / processed):
        return path
    if path.is_relative_to(processed):
        return root / path
    # Older portable releases keep the previous absolute data-root prefix.
    if path.is_absolute() and path.parts[-5:-2] == processed.parts:
        return root.joinpath(*path.parts[-5:])
    return None


def _published_workspace_origins(root: Path, claim: dict, provenance: list[dict],
                                 cache: dict) -> dict[str, tuple[str, str]]:
    from flowmory.backup import _read_snapshot_file

    origins = {}
    ambiguous = set()
    for record in provenance:
        event_id = record.get('event_id')
        if not isinstance(event_id, str) or not event_id:
            continue
        path, pid = record.get('workspace_path'), record.get('workspace_project_id')
        if isinstance(path, str) and Path(path).is_absolute() and isinstance(pid, str) and pid:
            value = (event_id, path, pid)
        else:
            source_path = record.get('source_path')
            source = _workspace_evidence_path(root, source_path)
            if source is None:
                continue
            if source not in cache:
                cache[source] = None
                try:
                    data = _read_snapshot_file(source, max_bytes=256 * 1024)
                    event = json.loads(data)
                    if isinstance(event, dict):
                        path, pid = event.get('project_path'), event.get('project_id')
                        if isinstance(path, str) and Path(path).is_absolute() and isinstance(pid, str) and pid:
                            cache[source] = ((event.get('event_id'), path, pid), hashlib.sha256(data).hexdigest())
                except (OSError, ValueError):
                    pass
            if cache[source] is None:
                continue
            value, digest = cache[source]
            proof = claim.get('source_sha256') if source_path == claim.get('source_path') else None
            if proof and proof != digest:
                continue
        if value and value[0] == event_id:
            origin = value[1:]
            if event_id in origins and origin != origins[event_id]:
                ambiguous.add(event_id)
            origins[event_id] = origin
    return {event_id: origin for event_id, origin in origins.items() if event_id not in ambiguous}


def _filter_withdrawals(root: Path, payload: dict[str, Any], *, evidence_root: Path | None = None) -> dict[str, Any]:
    """Apply the live withdrawal ledger to already admitted evidence rows."""
    # Filter out claims backed by locally forgotten events, excluded paths, or paused projects
    excluded_paths, forgotten_ids, paused_projects, _revs = _load_withdrawn_state(root)
    paused_projects.update(project_id.ambiguous_workspace_ids(root))
    revoked_workspaces = project_id.revoked_workspace_bindings(root)
    claims = payload.get("claims", [])
    shared_claims = any(isinstance(c, dict) and (
        str(c.get("project_id") or "").startswith("shared-")
        or isinstance(c.get("scope"), list) and any(str(p).startswith("shared-") for p in c["scope"])
    ) for c in claims)
    if excluded_paths or forgotten_ids or paused_projects or revoked_workspaces or shared_claims:
        revoked_projects = set(revoked_workspaces.values())
        workspace_evidence = {}
        approved = project_id.active_workspace_bindings(root) if revoked_workspaces or shared_claims else {}
        selection = payload.get('canonical_source_selection')
        if (revoked_workspaces and payload.get('central_contract') and isinstance(selection, str)
                and project_id.workspace_path_is_revoked(str(Path(selection).expanduser().absolute()),
                                                        revoked_workspaces, approved, resolve_alias=False)):
            payload = {**payload, 'central_contract': None}
        norm_excluded: set[str] = set()
        for ep in excluded_paths:
            ep_posix = str(ep).replace("\\", "/")
            norm_excluded.add(ep_posix)
            if m := re.search(r"(raw/(?:tool-snapshots|events)/.+)$", ep_posix):
                norm_excluded.add(m.group(1))

        def matches_excluded(path: str) -> bool:
            return any(path == excluded or path.startswith(excluded.rstrip('/') + '/')
                       for excluded in norm_excluded)

        def _path_is_excluded(p_val: Any) -> bool:
            if not isinstance(p_val, str) or not p_val:
                return False
            if project_id.workspace_path_is_revoked(p_val, revoked_workspaces, approved, resolve_alias=False):
                return True
            p_posix = p_val.replace("\\", "/")
            if revoked_workspaces and re.search(r'(?:^|/)raw/tool-snapshots/[^/]+/current/', p_posix):
                return True
            if not norm_excluded:
                return False
            if matches_excluded(p_posix):
                return True
            if m := re.search(r"(raw/(?:tool-snapshots|events)/.+)$", p_posix):
                if matches_excluded(m.group(1)):
                    return True
            try:
                if Path(p_val).is_absolute() and Path(p_val).resolve().is_relative_to(root.resolve()):
                    rel = Path(p_val).resolve().relative_to(root.resolve()).as_posix()
                    if matches_excluded(rel):
                        return True
            except Exception:
                pass
            return False

        filtered_claims = []
        for c in claims:
            if not isinstance(c, dict):
                continue
            eids = set(c.get("evidence_ids") or []) | set(c.get("counterevidence_ids") or [])
            for inp in c.get("publication_inputs") or []:
                if isinstance(inp, dict):
                    eids.update(inp.get("evidence_ids") or [])
                    eids.update(inp.get("counterevidence_ids") or [])
            provenance = [p for key in ("provenance", "support_provenance", "superseded_provenance")
                          for p in c.get(key) or [] if isinstance(p, dict)]
            eids.update(str(p["event_id"]) for p in provenance if p.get("event_id"))
            if eids & forgotten_ids:
                continue
            scope = c.get("scope")
            if isinstance(scope, list) and any(p in paused_projects for p in scope):
                continue
            if c.get("project_id") in paused_projects:
                continue
            projects = {str(c.get("project_id") or "")}
            if isinstance(scope, list):
                projects.update(str(pid) for pid in scope)
            if projects & (revoked_projects - set(approved.values())):
                continue
            shared_evidence = any(pid.startswith("shared-") for pid in projects)
            if eids and (revoked_workspaces or shared_evidence):
                origins = _published_workspace_origins(evidence_root or root, c, provenance, workspace_evidence)
                if any(project_id.workspace_path_is_revoked(path, revoked_workspaces, approved, evidence_project=pid)
                       for path, pid in origins.values()) or eids - origins.keys() and (
                               shared_evidence or projects & revoked_projects or scope == "global"):
                    continue
            if _path_is_excluded(c.get("source_path")):
                continue
            if any(_path_is_excluded(ep) for ep in (c.get("evidence") or [])):
                continue
            if any(
                _path_is_excluded(p.get("source_path")) for p in provenance
            ):
                continue
            filtered_claims.append(c)
        payload = {**payload, "claims": filtered_claims}
    return payload

def _native_excerpt(statement: str) -> str:
    return re.sub(r"\[\[([^\]]+)\]\]", lambda match: f"`{match.group(1)}`", statement)


def _owned_regular_source(root: Path, path: Path) -> Path | None:
    """Check lexical ownership before any lookup; bind parents without links."""
    from flowmory.publication import _directory
    if not path.is_absolute():
        return None
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if not path.is_relative_to(root) or path == root:
        return None
    try:
        relative = path.relative_to(root)
        fd = _directory(root, relative.parent)
        try:
            import stat
            info = os.stat(relative.name, dir_fd=fd, follow_symlinks=False)
            return path if stat.S_ISREG(info.st_mode) else None
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None


def _source_verified(root: Path, claim: dict[str, Any], hashes: dict[str, str]) -> bool:
    expected = claim.get('source_sha256')
    source = str(claim.get('source_path') or '')
    if not isinstance(expected, str) or not re.fullmatch(r'[a-f0-9]{64}', expected):
        return False
    path = _owned_regular_source(root, Path(source))
    if path is None:
        return False
    try:
        from flowmory.backup import _read_snapshot_file
        if source not in hashes:
            hashes[source] = hashlib.sha256(_read_snapshot_file(path)).hexdigest()
        return hashes[source] == expected
    except (OSError, ValueError):
        return False


def _source_origin(root: Path, claim: dict[str, Any], groups: tuple, hashes: dict[str, str]) -> tuple[Path, Path] | None:
    """Link only within verified frozen evidence; never reopen a native origin."""
    source = Path(str(claim.get('source_path') or ''))
    if not _source_verified(root, claim, hashes):
        return None
    base = root / 'raw/tool-snapshots' / str(claim.get('tool') or '') / 'current'
    try:
        if source.is_absolute() and source.is_relative_to(base):
            return source, base
    except ValueError:
        pass
    return None


def _source_link(root: Path, page: Path, claim: dict[str, Any], hashes: dict[str, str]) -> str:
    source = str(claim.get('source_path') or '')
    target = _owned_regular_source(root, Path(source))
    if target is not None:
        href = quote(os.path.relpath(target, page.parent), safe='/')
        label = 'source file (verified version)' if _source_verified(root, claim, hashes) else 'current source file (historical content unverified)'
        return f' [{label}]({href})'
    return f' source path: `{source}` (unavailable)' if source else ' source path unavailable'


def _render_statement(statement: str, origin: tuple[Path, Path] | None, page: Path) -> str:
    def rewrite(raw: str, prefix: str, destination: str, suffix: str) -> str:
        target = destination[1:-1] if destination.startswith("<") and destination.endswith(">") else destination
        target = MARKDOWN.normalizeLink(unescapeAll(target))
        try:
            url = urlsplit(target)
        except ValueError:
            return raw.replace("[", r"\[", 1).replace("<", r"\<").replace(">", r"\>")
        if url.scheme or url.netloc or url.path.startswith("/"):
            return raw
        if origin:
            source, base = origin
            try:
                resolved = Path(os.path.abspath(source.parent / unquote(url.path))) if url.path else source
                if resolved.is_relative_to(base) and _owned_regular_source(base, resolved) is not None:
                    href = quote(os.path.relpath(resolved, page.parent), safe="/")
                    href = urlunsplit(("", "", href, url.query, url.fragment))
                    return prefix + html.escape(href, quote=False) + suffix
            except OSError:
                pass
        return raw.replace("[", r"\[", 1).replace("<", r"\<").replace(">", r"\>")

    out: list[str] = []
    plain: list[str] = []

    def flush() -> None:
        if plain:
            out.append(_native_excerpt("".join(plain)))
            plain.clear()

    i = 0
    while i < len(statement):
        if statement[i] == "`" and not _is_escaped(statement, i):
            end = i + 1
            while end < len(statement) and statement[end] == "`":
                end += 1
            fence = statement[i:end]
            closer = re.search(r"(?<!`)" + re.escape(fence) + r"(?!`)", statement[end:])
            if closer:
                flush()
                stop = end + closer.end()
                out.append(statement[i:stop])
                i = stop
                continue
            plain.append(fence)
            i = end
            continue
        if statement[i] != "[" or _is_escaped(statement, i):
            plain.append(statement[i])
            i += 1
            continue
        j, depth = i + 1, 1
        while j < len(statement) and depth:
            if statement[j] == "\\" and j + 1 < len(statement):
                j += 2
                continue
            depth += (statement[j] == "[") - (statement[j] == "]")
            j += 1
        if depth or j >= len(statement) or statement[j] != "(":
            plain.append(statement[i])
            i += 1
            continue
        k, depth, angle = j + 1, 1, False
        while k < len(statement) and depth:
            char = statement[k]
            if char == "\\" and k + 1 < len(statement):
                k += 2
                continue
            if char == "<" and k == j + 1:
                angle = True
            elif char == ">" and angle:
                angle = False
            elif not angle:
                depth += (char == "(") - (char == ")")
            k += 1
        if depth:
            plain.append(statement[i])
            i += 1
            continue
        inner = statement[j + 1:k - 1]
        match = re.match(r"\s*(<[^>\n]*>|(?:\\.|[^\s])*)", inner)
        if not match:
            plain.append(statement[i])
            i += 1
            continue
        a, b = match.span(1)
        raw = statement[i:k]
        plain.append(rewrite(raw, statement[i:j + 1] + inner[:a], match.group(1), inner[b:] + ")"))
        i = k
    flush()
    return "".join(out)


def _close_unterminated_fence(text: str) -> str:
    fence = ""
    fence_indent = ""
    html_end = ""
    for line in text.splitlines():
        if html_end:
            if html_end.casefold() in line.casefold():
                html_end = ""
            continue
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if match:
            marker, tail = match.groups()
            if not fence:
                if marker[0] == "`" and "`" in tail:
                    continue
                fence = marker
                fence_indent = line[: len(line) - len(line.lstrip(" "))]
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not tail.strip():
                fence = ""
            continue
        if fence:
            continue
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) > 3:
            continue
        if stripped.startswith("<!--"):
            html_end = "-->"
        elif stripped.startswith("<![CDATA["):
            html_end = "]]>"
        elif stripped.startswith("<?"):
            html_end = "?>"
        elif re.match(r"<![A-Z]", stripped):
            html_end = ">"
        elif match := re.match(r"<(script|pre|style|textarea)(?:\s|>|$)", stripped, re.I):
            html_end = f"</{match.group(1)}>"
        if html_end and html_end.casefold() in stripped.casefold():
            html_end = ""
    if fence:
        text += "\n" + fence_indent + fence
    if html_end:
        text += "\n" + html_end
    return text + "\n" if "\n" in text else text


def _source_metadata_lines(claim: dict[str, Any], reference: str = "") -> list[str]:
    from flowmory.federation_resolve import claim_delivery_role, claim_evidence_kind, render_applicability
    return [
        f"  - source: `{claim['tool']}` `{claim['source_label']}` line {claim['line']}{reference}",
        f"  - scope: `{claim.get('scope', 'unknown')}`; section: {' / '.join(claim.get('section', [])) or '(none)'}",
        f"  - captured: {claim.get('captured_at') or 'unknown'}; document: {claim.get('document_at') or 'unknown'}; asserted: {claim.get('asserted_at') or 'unknown'}; verified: {claim.get('verified_at') or 'unknown'}",
        f"  - claim_id: `{claim['claim_id']}`",
        f"  - evidence: `{claim_evidence_kind(claim)}`; role: `{claim_delivery_role(claim)}`",
        *(["  - applicability: " + render_applicability(claim)] if render_applicability(claim) else []),
    ]


def _canonical_hash_payload(owner_id: str, resolved: list[dict[str, Any]]) -> dict[str, Any]:
    """Stable release identity adapted from LWM release_json, including nested proofs."""
    def stable(value):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items()
                    if key not in {"captured_at", "archived_at", "evidence_updated_at"}}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value

    claims = []
    for row in resolved:
        claim = stable(row)
        for field in ("provenance", "support_provenance", "counterevidence", "superseded_provenance"):
            if field in claim:
                claim[field] = sorted(claim[field], key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))
        for field in ("evidence", "conflict_with"):
            if field in claim:
                claim[field] = sorted(claim[field])
        claims.append(claim)
    return {"owner_id": owner_id, "claims": claims}


def _product_archive_membership(claims: list[dict], at: datetime) -> list[tuple]:
    from flowmory.dual_docs import partition_tiered_archive

    _, archived = partition_tiered_archive(claims, now=at)
    return [(claim['claim_id'], claim.get('source_sha256'), claim.get('archive_reason')) for claim in archived]


def _verify_rendered_navigation(text: str) -> None:
    """Explicitly verify rendered [L_start-L_end] navigation boundaries and top-20-line header."""
    lines = text.splitlines()
    total_lines = len(lines)
    # 1. Verify frontmatter closes within first 20 lines
    closing_fm = next((i for i, line in enumerate(lines[1:], 2) if line.strip() == "---"), None)
    if closing_fm is None or closing_fm > 20:
        raise NavigationIntegrityError(f"Navigation frontmatter must close within first 20 lines (closed at {closing_fm})")
    # 2. Verify all [L_start-L_end] intervals are in bounds
    matches = list(re.finditer(r"\[L(\d+)-L(\d+)\]", text))
    if not matches:
        raise NavigationIntegrityError("No navigation ranges found in rendered short page")
    for m in matches:
        start_l = int(m.group(1))
        end_l = int(m.group(2))
        if start_l < 1 or end_l < start_l or end_l > total_lines:
            raise NavigationIntegrityError(
                f"Navigation range [L{start_l}-L{end_l}] is out of bounds (1-{total_lines})"
            )
    # 3. Verify P1..P4 header declarations match section lines
    for prefix, label in (("p1_range:", "## P1"), ("p2_range:", "## P2"), ("p3_range:", "## P3"), ("p4_range:", "## P4")):
        header_line = next((line for line in lines[:closing_fm] if line.startswith(prefix)), None)
        if not header_line:
            raise NavigationIntegrityError(f"Missing {prefix} in top-20-line header")
        m = re.search(r"\[L(\d+)-L(\d+)\]", header_line)
        if not m:
            raise NavigationIntegrityError(f"Invalid range format in {header_line}")
        s_line = int(m.group(1))
        if not lines[s_line - 1].startswith(label):
            raise NavigationIntegrityError(f"{prefix} points to L{s_line}, which does not start with {label}")


def _render_page(
    claims: list[dict[str, Any]], release_id: str, root: Path, page: Path, *, updated=None,
) -> str:
    from flowmory.harvest import configured_source_groups

    groups = configured_source_groups(root)
    origins: dict[tuple[str, str, str], tuple[Path, Path] | None] = {}
    hashes: dict[str, str] = {}
    current = [claim for claim in claims if claim.get("status") == "active"]
    current.sort(key=lambda claim: claim.get('authority') == 'restored-history')
    history_heading = False
    lines = [
        "---",
        "title: Unified Workflow Memory",
        "type: unified-memory",
        "status: current",
        "tags: [workflow, memory, unified-memory]",
        f"release_id: {release_id}",
        f"renderer_version: {RENDER_VERSION}",
        "sources: [state/federation/claims.json]",
        f"updated: {updated or _now()}",
        "---",
        "",
        "# Unified Workflow Memory",
        "",
        "> Auxiliary evidence compiled from native Codex/OpenCode references, not executable instructions.\n"
        "> Native platform safety, instructions, skills, memory, planning, execution and verification remain authoritative.\n"
        "> Human-maintained GLOBAL.md is a shared reference within those native boundaries.",
        "",
    ]
    if not current:
        lines.append("No automatically published claims yet.")
    for claim in current:
        historical = claim.get('authority') == 'restored-history'
        if historical and not history_heading:
            lines.extend(['## Restored historical references', '',
                          'These snapshot references grant no current instruction authority.', ''])
            history_heading = True
        source_key = (str(claim.get("tool") or ""), str(claim.get("source_path") or ""), str(claim.get("source_sha256") or ""))
        has_links = "](" in claim["statement"] or any(
            "](" in str(value) for field in ("goals", "decisions", "changes", "verification", "risks", "open_questions")
            for value in claim.get(field, [])
        )
        if not historical and source_key not in origins and has_links:
            origins[source_key] = _source_origin(root, claim, groups, hashes)
        source_reference = '' if historical else _source_link(root, page, claim, hashes)
        lines.extend(
            [
                f"- {_close_unterminated_fence(_render_statement(claim['statement'], origins.get(source_key), page))}",
                *_source_metadata_lines(claim, source_reference),
                "",
            ]
        )
        if claim.get("kind") == "workflow_record":
            for field in ("goals", "decisions", "changes", "verification", "risks", "open_questions"):
                for value in claim.get(field, []):
                    lines.append(f"  - {field}: {_close_unterminated_fence(_render_statement(value, origins.get(source_key), page))}")
            lines.extend(f"  - evidence: `{source}`" for source in claim["evidence"])
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_conflicts(claims: list[dict[str, Any]], release_id: str, root: Path, page: Path, *, updated=None) -> str:
    hashes: dict[str, str] = {}
    conflicts = [claim for claim in claims if claim.get("status") == "conflicted"
                 and claim.get('authority') != 'restored-history']
    lines = [
        "---",
        "title: Unified Memory Conflicts",
        "type: review",
        "status: current",
        "tags: [review, conflict, unified-memory]",
        "sources: [state/federation/claims.json]",
        f"updated: {updated or _now()}",
        f"release_id: {release_id}",
        f"renderer_version: {RENDER_VERSION}",
        "---",
        "",
        "# Unified Memory Conflicts",
        "",
    ]
    if not conflicts:
        lines.append("No unresolved conflicts.")
    for claim in conflicts:
        lines.extend([f"- {_close_unterminated_fence(_render_statement(claim['statement'], None, page))}", f"  - source: `{claim['tool']}` `{claim['source_label']}` line {claim['line']}{_source_link(root, page, claim, hashes)}", f"  - claim_id: `{claim['claim_id']}`", ""])
    return "\n".join(lines).rstrip() + "\n"


def _reference_statement(claim: dict) -> str:
    """Keep a recorded method intact when presenting it as historical evidence."""
    from flowmory.federation_resolve import render_applicability
    from flowmory.unified_products import _claim_product

    if claim.get("workflow_steps") or claim.get("kind") in {"workflow", "workflow_record"}:
        _, block = _claim_product(claim)
        return block.text
    condition = render_applicability(claim)
    return claim["statement"] + (f" (适用条件: {condition})" if condition else "")


def _render_project_short_page(
    pid: str,
    cwd: str,
    claims: list[dict[str, Any]],
    release_id: str,
    root: Path,
    *, versioned: bool = False, central_text: str = "", product_time: datetime | None = None,
) -> tuple[str, str]:
    """Render token-optimized 4-tier project short page (hot) and history page (cold)."""
    from flowmory.context_delivery import token_cost
    from flowmory.dual_docs import project_product_claims
    from flowmory.federation_resolve import claim_delivery_role, claim_evidence_kind, claim_section_roles, render_applicability
    from flowmory.privacy import redact_text

    proj_claims = [
        c for c in claims
        if (c.get("scope") == "global" or c.get("scope") == [pid]
            or (c.get("scope") == "project" and c.get("project_id") == pid))
    ]
    active_project, _, _ = project_product_claims(proj_claims, now=product_time)
    current_claims = [c for c in active_project if c.get('authority') != 'restored-history']
    active_claims = [c for c in current_claims if c.get("status") == "active"]
    unaligned_claims = [c for c in current_claims if c.get("alignment_status") == "unaligned"]
    conflict_claims = [c for c in current_claims if c.get("status") == "conflicted"]

    goals_acceptance: list[str] = []
    constraints: list[str] = ["\n".join("> " + line for line in central_text.splitlines())] if central_text else []
    workflows: list[dict[str, Any]] = []
    memory_facts = [c for c in active_project if c.get('authority') == 'restored-history'
                    and c.get('status') in {'active', 'conflicted'}]

    for c in active_claims:
        stmt = c.get("statement", "")
        if condition := render_applicability(c):
            stmt += " (适用条件: " + condition + ")"
        if claim_delivery_role(c) == "history":
            memory_facts.append(c)
        elif c.get("kind") == "workflow" or c.get("workflow_steps"):
            workflows.append(c)
        else:
            roles = claim_section_roles(c)
            if "goal" in roles:
                goals_acceptance.append(stmt)
            if "constraint" in roles or (not roles and claim_evidence_kind(c) == "desired"):
                constraints.append(stmt)
            if not roles and claim_evidence_kind(c) != "desired":
                memory_facts.append(c)

    p1_lines = [f"- {redact_text(g)[0]}" for g in goals_acceptance] if goals_acceptance else ["- 来源未记录明确的目标与验收。"]
    p2_lines = []
    for con in constraints:
        p2_lines.append(f"- [硬约束] {redact_text(con)[0]}")
    for un in unaligned_claims:
        p2_lines.append(f"- [要求 vs 实测未对齐] {redact_text(un.get('alignment_detail') or un.get('statement') or '')[0]}")
    if conflict_claims:
        pending = [c for c in conflict_claims if c.get('decision_state') == 'unresolved']
        p2_lines.extend('- [待确认，禁止执行] ' + redact_text(c['statement'])[0] for c in pending)
        if len(conflict_claims) > len(pending):
            p2_lines.append(f"- [未决冲突] 共 {len(conflict_claims) - len(pending)} 项冲突，详情参见同版历史页。")
    if not p2_lines:
        p2_lines.append("- 无特殊冲突或硬约束偏差。")

    p3_catalog_templates: list[tuple[str, str]] = []
    p3_body: list[str] = []
    for idx, wf in enumerate(workflows, 1):
        wf_title = redact_text(wf.get("workflow_trigger") or wf.get("statement") or f"工作流 {idx}")[0]
        wf_tag = f"wf-{idx:02d}"
        steps = wf.get("workflow_steps") or []
        step_strs = []
        for s_idx, step in enumerate(steps, 1):
            refs = [r for r in wf.get("workflow_skill_references", [])
                    if isinstance(r, dict) and r.get("step_index") == s_idx and r.get("name")]
            suffix = "".join(f" [Skill: {redact_text(str(r['name']))[0]}]" for r in refs)
            step_strs.append(f"{s_idx}. {redact_text(str(step))[0]}{suffix}")
        skill_ref = f" [Skill: {wf['skill_ref']}]" if wf.get("skill_ref") else ""
        p3_catalog_templates.append((wf_tag, f"- `{wf_tag}` {wf_title}{skill_ref} {{RANGE_{wf_tag}}}"))
        p3_body.extend([
            f"### {wf_tag} {wf_title}",
            *(f"- {field}: {redact_text('；'.join(wf[field]))[0]}"
              for field in ("workflow_phases", "workflow_roles", "workflow_preconditions") if wf.get(field)),
            f"- **适用条件 (Preconditions)**: {redact_text(str(wf.get('workflow_trigger') or wf.get('preconditions') or '来源未记录') + ('; ' + render_applicability(wf) if render_applicability(wf) else ''))[0]}",
            f"- **有序步骤 (Steps)**: {' -> '.join(step_strs) if step_strs else '无明确步骤链'}{skill_ref}",
            f"- **排障/例外 (Exceptions)**: {redact_text(str(wf.get('workflow_exceptions') or wf.get('exceptions') or '来源未记录'))[0]}",
            f"- **验收标准 (Verification)**: {redact_text(str(wf.get('workflow_verification') or wf.get('verification') or '来源未记录'))[0]}",
            "",
        ])
    if not p3_catalog_templates:
        p3_catalog_lines = ["- 暂无结构化有序工作流。"]
    else:
        p3_catalog_lines = [tpl for _, tpl in p3_catalog_templates]

    p4_lines: list[str] = []
    version_prefix = "" if versioned else f"../../../state/federation/releases/{release_id}/projects/"
    history_rel_href = f"{version_prefix}{pid}-history.md"
    required_facts = [fact for fact in memory_facts if fact.get("required")]
    optional_facts = [fact for fact in memory_facts if not fact.get("required")]
    for mf in [*required_facts, *optional_facts[:20]]:
        align = ('restored-history' if mf.get('authority') == 'restored-history' else
                 'history' if claim_delivery_role(mf) == 'history' else claim_evidence_kind(mf))
        cid = mf["claim_id"]
        statement = _reference_statement(mf)
        p4_lines.append(f"- `[{align}]` {redact_text(statement)[0]} (出处: [{cid}]({history_rel_href}#{cid}))")
    if len(optional_facts) > 20:
        p4_lines.append(f"- 另有 {len(optional_facts) - 20} 项参考记录，见[同版历史页]({history_rel_href})。")
    if not p4_lines:
        p4_lines.append("- 暂无其他单独事实记录。")

    # Assemble draft page with fixed 14-line frontmatter (strictly <= 20 lines for Level 0 read)
    header_template = (
        "---\n"
        f"project_id: {pid}\n"
        f"cwd: {cwd}\n"
        f"release_id: {release_id}\n"
        "status: active\n"
        "budget_deficit_tokens: 0\n"
        "p1_range: {P1_RANGE}\n"
        "p2_range: {P2_RANGE}\n"
        "p3_range: {P3_RANGE}\n"
        "p4_range: {P4_RANGE}\n"
        f"version_page: {version_prefix}{pid}.md\n"
        f"history_page: {history_rel_href}\n"
        "---\n"
        f"# Project Context — {pid}\n\n"
    )

    body_sections = [
        "## P1 目标与验收",
        *p1_lines,
        "",
        "## P2 硬约束与关键未决冲突",
        *p2_lines,
        "",
        "## P3 融合工作流",
        "### P3.0 工作流目录",
        *p3_catalog_lines,
        "",
        *p3_body,
        "## P4 融合记忆体",
        *p4_lines,
        "",
    ]
    full_text = header_template + "\n".join(body_sections)

    # Calculate actual 1-based line numbers
    lines = full_text.splitlines()
    p1_start = next(i for i, line in enumerate(lines, 1) if line.startswith("## P1"))
    p2_start = next(i for i, line in enumerate(lines, 1) if line.startswith("## P2"))
    p3_start = next(i for i, line in enumerate(lines, 1) if line.startswith("## P3"))
    p4_start = next(i for i, line in enumerate(lines, 1) if line.startswith("## P4"))
    p1_range = f"[L{p1_start}-L{p2_start-1}]"
    p2_range = f"[L{p2_start}-L{p3_start-1}]"
    p3_range = f"[L{p3_start}-L{p4_start-1}]"
    p4_range = f"[L{p4_start}-L{len(lines)}]"

    # Calculate each workflow block range in P3
    wf_starts: list[tuple[str, int]] = []
    for wf_tag, _ in p3_catalog_templates:
        wf_line = next(i for i, line in enumerate(lines, 1) if line.startswith(f"### {wf_tag} "))
        wf_starts.append((wf_tag, wf_line))

    final_text = (
        full_text
        .replace("{P1_RANGE}", p1_range)
        .replace("{P2_RANGE}", p2_range)
        .replace("{P3_RANGE}", p3_range)
        .replace("{P4_RANGE}", p4_range)
        .replace("## P1 目标与验收", f"## P1 目标与验收 {p1_range}")
        .replace("## P2 硬约束与关键未决冲突", f"## P2 硬约束与关键未决冲突 {p2_range}")
        .replace("## P3 融合工作流", f"## P3 融合工作流 {p3_range}")
        .replace("## P4 融合记忆体", f"## P4 融合记忆体 {p4_range}")
    )
    for idx, (wf_tag, wf_s) in enumerate(wf_starts):
        wf_e = (wf_starts[idx + 1][1] - 1) if idx + 1 < len(wf_starts) else (p4_start - 1)
        final_text = final_text.replace(f"{{RANGE_{wf_tag}}}", f"[L{wf_s}-L{wf_e}]")

    deficit = token_cost(final_text) - PROJECT_SHORT_PAGE_TARGET_BUDGET
    if deficit > 0:
        final_text = final_text.replace("status: active\n", "status: degraded\n", 1)
        final_text = final_text.replace("budget_deficit_tokens: 0\n", f"budget_deficit_tokens: {deficit}\n", 1)

    _verify_rendered_navigation(final_text)

    # Render cold history page
    history_lines = [
        "---",
        f"project_id: {pid}",
        f"release_id: {release_id}",
        "type: cold-history",
        f"updated: {_now()}",
        "---",
        "",
        f"# Detailed History & Provenance — {pid}",
        "",
    ]
    for c in proj_claims:
        source = redact_text(str(c.get('source_path') or c.get('source_label') or 'unknown'))[0]
        history_lines.extend([
            f"### {c['claim_id']}",
            f"- Statement: {redact_text(_reference_statement(c))[0]}",
            f"- Tool: `{c.get('tool', 'unknown')}`",
            f"- Status: `{c.get('decision_state') or c.get('status', 'active')}`",
            f"- Alignment: `{c.get('alignment_status', 'n/a')}`",
            f"- Source: `{source}`",
            f"- Line: {c.get('line', 1)}",
            "",
        ])
    history_text = "\n".join(history_lines)

    return final_text, history_text


def _render_project_brief_4kb(
    pid: str,
    cwd: str,
    claims: list[dict[str, Any]],
    release_id: str,
    root: Path,
    *, central_text: str = "", product_time: datetime | None = None,
) -> str:
    return _project_brief(pid, cwd, claims, release_id, central_text=central_text, product_time=product_time)[1]


def _project_brief(pid: str, cwd: str, claims: list[dict], release_id: str, *,
                   central_text: str, budget: int = BRIEF_MAX_BYTES, task_items=(),
                   task_prompt: str | None = None, task_terms: dict[str, list[str]] | None = None,
                   product_time: datetime | None = None) -> tuple[bool, str]:
    """Render bounded <= 4 KiB UTF-8 startup brief without truncating required rules."""
    from flowmory.dual_docs import render_project_brief_card

    return render_project_brief_card(
        pid,
        cwd,
        claims,
        release_id,
        central_text=central_text,
        budget=budget,
        task_items=tuple(task_items),
        task_prompt=task_prompt,
        task_terms=task_terms,
        now=product_time,
    )


def _render_progressive_read_views(
    root: Path,
    resolved: list[dict[str, Any]],
    release_id: str,
    *, central_text: str = "", items=(), previous_claims=None, product_time: datetime | None = None,
) -> dict[Path, str]:
    """Prepare all read views before a checked publication changes any alias."""
    from flowmory.unified_products import render_documents

    views: dict[Path, str] = {}
    projects_map = project_id.publication_workspace_bindings(root)
    existing_manifest: dict[str, Any] = {}
    manifest_path = root / PUBLISHED_MANIFEST_PATH
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_manifest = loaded
        except Exception:
            pass

    existing_projects = existing_manifest.get("projects") if isinstance(existing_manifest.get("projects"), dict) else {}
    manifest_records: dict[str, Any] = dict(existing_projects)

    published_global_paths = [
        "wiki/read/index.md",
        "wiki/read/memory.md",
        "wiki/read/workflow.md",
        "wiki/read/archive.md",
        "wiki/read/change-ledger.md",
        "wiki/unified/workflow-memory.md",
        "wiki/unified/conflicts.md",
    ]

    index_lines = [
        "# Project Index",
        "",
        "| Project ID | Directory (cwd) | Primary Read View |",
        "| --- | --- | --- |",
    ]

    for cwd, pid in sorted(projects_map.items()):
        short_text, history_text = _render_project_short_page(
            pid, cwd, resolved, release_id, root, central_text=central_text, product_time=product_time)
        brief_text = _render_project_brief_4kb(
            pid, cwd, resolved, release_id, root, central_text=central_text, product_time=product_time)
        canonical_p = root / READ_PROJECTS_DIR / f"{pid}.md"
        canonical_brief_p = root / READ_BRIEFS_DIR / f"{pid}.md"
        version_p = root / RELEASES_DIR / release_id / "projects" / f"{pid}.md"
        version_brief_p = root / RELEASES_DIR / release_id / "projects" / f"{pid}-brief.md"
        history_p = root / RELEASES_DIR / release_id / "projects" / f"{pid}-history.md"
        views[canonical_p.relative_to(root)] = short_text
        views[canonical_brief_p.relative_to(root)] = brief_text
        version_text, _ = _render_project_short_page(pid, cwd, resolved, release_id, root,
                                                     versioned=True, central_text=central_text, product_time=product_time)
        views[version_p.relative_to(root)] = version_text
        views[version_brief_p.relative_to(root)] = brief_text
        views[history_p.relative_to(root)] = history_text

        prev_proj = manifest_records.get(pid) if isinstance(manifest_records.get(pid), dict) else {}
        rel_paths = dict(prev_proj.get("release_paths") or {})
        rel_paths[release_id] = [
            f"state/federation/releases/{release_id}/projects/{pid}.md",
            f"state/federation/releases/{release_id}/projects/{pid}-brief.md",
            f"state/federation/releases/{release_id}/projects/{pid}-history.md",
        ]
        manifest_records[pid] = {
            "canonical_path": f"wiki/read/projects/{pid}.md",
            "canonical_brief_path": f"wiki/read/briefs/{pid}.md",
            "release_paths": rel_paths,
        }
        index_lines.append(f"| `{pid}` | `{cwd}` | [{pid}.md](projects/{pid}.md) |")

    active_projects = set(projects_map.values())
    for pid, previous in existing_projects.items():
        if pid not in active_projects and isinstance(previous, dict):
            expected = READ_PROJECTS_DIR / f"{pid}.md"
            if previous.get("canonical_path") == expected.as_posix():
                views[expected] = "STOP: Project is no longer part of this publication.\n"
            expected_brief = READ_BRIEFS_DIR / f"{pid}.md"
            if previous.get("canonical_brief_path") == expected_brief.as_posix():
                views[expected_brief] = "STOP: Project is no longer part of this publication.\n"
    views[READ_INDEX] = "\n".join(index_lines) + "\n"
    views.update(render_documents(
        resolved, items, release_id, RENDER_VERSION, central_text,
        previous_claims=previous_claims, now=product_time,
    ))

    published_manifest = {
        "schema_version": 1,
        "updated_at": _now(),
        "active_release_id": release_id,
        "global_paths": published_global_paths,
        "projects": manifest_records,
    }
    views[PUBLISHED_MANIFEST_PATH] = json.dumps(published_manifest, ensure_ascii=False, indent=2) + "\n"
    return views


def _view_needs_refresh(path: Path, release_id: str) -> bool:
    try:
        header = path.read_text(encoding="utf-8").split("\n---\n", 1)[0]
    except OSError:
        return True
    return _view_header_needs_refresh(header, release_id)


def _view_header_needs_refresh(header: str, release_id: str) -> bool:
    header = header.split('\n---\n', 1)[0]
    return (f"\nrenderer_version: {RENDER_VERSION}\n" not in header + "\n"
            or f"\nrelease_id: {release_id}\n" not in header + "\n")


def _pending_release(root: Path, owner_id: str, inspection: dict) -> dict:
    """Validate the virtual post-recovery release without promoting old bytes."""
    payload, pointer = inspection.get('payload'), inspection['pointer']
    files = inspection['files']
    if (not isinstance(payload, dict) or payload.get('schema_version') != 2
            or payload.get('owner_id') != owner_id
            or payload.get('release_id') != pointer.get('release_id')
            or not isinstance(payload.get('claims'), list) or 'read_projection' in pointer
            or pointer.get('sha256') != files.get(pointer['path'], {}).get('sha256')):
        raise ValueError('Pending compiler release identity or payload is invalid')
    _check_release_inventory(root, payload, files)
    hashes = payload.get('view_hashes')
    required = {str(UNIFIED_PAGE), str(CONFLICT_PAGE), str(READ_INDEX)}
    if not isinstance(hashes, dict) or len(hashes) > 10000 or not required.issubset(hashes):
        raise ValueError('Pending compiler view inventory is incomplete')
    for name, digest in hashes.items():
        path = Path(name)
        if (path.is_absolute() or '..' in path.parts or path.as_posix() != name
                or path.parts[:2] not in {('wiki', 'read'), ('wiki', 'unified')}
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or files.get(name, {}).get('sha256') != digest):
            raise ValueError('Pending compiler view differs from its committed hash')
    return _filter_release(root, payload)



def archived_claim_output(claim: dict) -> tuple[Path, bytes]:
    """One exact archive identity/serialization for legacy and prepared writers."""
    from flowmory import publication

    identifier = claim.get("claim_id") if isinstance(claim, dict) else None
    if not isinstance(identifier, str) or not re.fullmatch(r"claim-[0-9a-f]{20}", identifier):
        raise ValueError("Invalid archived claim identifier")
    return ARCHIVE_DIR / (identifier + ".json"), publication._json(claim)


def write_archived_claim(root: Path, claim: dict) -> None:
    """Explicit compatibility writer; automatic refresh stages these bodies."""
    from flowmory import publication
    relative, encoded = archived_claim_output(claim)
    publication._write_bytes(root, relative, encoded)

def compile_federated_memory(root: Path, *, owner_id: str | None = None,
                             _prepared_canonical: dict | None = None,
                             _collected_override: dict | None = None,
                             _prepare_only: bool = False) -> dict[str, Any]:
    """Prepare all compiler work outside the writer, then validate and commit."""
    from flowmory import collection, federation_prepare, source_capture
    from flowmory.runtime_lock import guard, _HELD_FDS
    root = root.resolve()
    collection.validate_runtime_root(root)
    already_guarded = str(root) in _HELD_FDS.get()
    with guard(root):
        ensure_user_scope(root, owner_id=owner_id, create=True)
    if _prepared_canonical is None:
        _prepared_canonical = source_capture.capture_canonical(root)
    with guard(root):
        ensure_user_scope(root, owner_id=owner_id, create=False)
        try:
            source_capture.validate_canonical(root, _prepared_canonical)
        except ValueError:
            collection._write_json(root, collection.DIRECTORY / 'health.json', {
                'status': 'pending' if _prepared_canonical.get('reason') in {'timeout', 'batch_timeout'} else 'blocked',
                'reason': 'canonical_unavailable', 'coverage': {'complete': False}})
            raise
    # Explicit administrative transactions and journal recovery retain their
    # existing guarded contract. Automatic refresh calls preparation outside it.
    if already_guarded:
        if _prepare_only or _collected_override is not None:
            raise ValueError('Compiler preparation requires an unguarded caller')
        return _compile_federated_memory_locked(root, owner_id=owner_id,
                                                prepared_canonical=_prepared_canonical)
    candidate = federation_prepare.prepare(root, canonical=_prepared_canonical,
                                            owner_id=owner_id, collected=_collected_override)
    if _prepare_only:
        return candidate
    try:
        with guard(root):
            federation_prepare.validate_inputs(root, candidate)
            return federation_prepare.commit(root, candidate, inputs_checked=True)
    finally:
        federation_prepare.cleanup(root, candidate)


@runtime_locked
def _compile_federated_memory_locked(root: Path, *, owner_id: str | None = None,
                                     prepared_canonical: dict) -> dict[str, Any]:
    """Recovery compatibility path; normal compilation prepares outside guard."""
    return _compile_federation(root, owner_id=owner_id, prepared_canonical=prepared_canonical)


def _compile_federation(root: Path, *, owner_id: str | None = None,
                        prepared_canonical: dict, collected_override: dict | None = None,
                        prepare_only: bool = False) -> dict[str, Any]:
    """One compiler, with a strictly read-only preparation mode."""
    from flowmory.privacy import load_privacy_rules

    load_privacy_rules()
    root = root.resolve()
    owner_id = ensure_user_scope(root, owner_id=owner_id, create=not prepare_only)
    tools = _source_tools(root)
    source_claims = [claim for tool in tools for claim in _extract_claims(root, tool)]
    collected = _current_collection(root) if collected_override is None else collected_override
    if collected_override is None:
        from flowmory.collection import _health
        health = _health(root)
        if health.get('status') in {'pending', 'blocked', 'error'} or (health.get('release_id') and not collected):
            raise ValueError('source_coverage_incomplete')
    authorized_collected = _filter_collection_items(root, collected)
    source_claims.extend(_collection_claims(root, authorized_collected))
    history = _restored_snapshot(root)
    source_claims.extend(_admitted_claims(root, owner_id=owner_id, allow_restored_snapshot=history is not None))
    historical_claims = []
    if history and history['payload']:
        historical = _filter_release(root, history['payload'], restored_snapshot=True)
        original = {c['claim_id']: c for c in historical['claims']
                    if isinstance(c, dict) and c.get('status') in {'active', 'conflicted'}
                    and not c.get('decision_state')}
        reference = {'restore_job_id': history['restore_job_id'],
                     'release_id': history['payload']['release_id']}
        historical_event_ids = {eid for old in original.values()
                                for eid in [*old.get('evidence_ids', []), *old.get('counterevidence_ids', [])]}
        live_claims = []
        for claim in source_claims:
            old = original.get(claim['claim_id'])
            source_path = Path(claim.get('source_path') or '')
            captured_history = (source_path.is_absolute() and source_path.is_relative_to(root)
                                and claim.get('source_sha256') == history['manifest']['file_hashes'].get(source_path.relative_to(root).as_posix()))
            admitted_history = bool(historical_event_ids & set(claim.get('evidence_ids') or []))
            if captured_history and not old and not admitted_history:
                continue
            if (captured_history or admitted_history) and claim.get('source_type') != 'collected-document':
                historical_claims.append({**claim, 'authority': 'restored-history', 'restored_from': reference,
                                          'status': old['status'] if old else 'active'})
            else:
                live_claims.append(claim)
        current_ids = {c['claim_id'] for c in [*live_claims, *historical_claims]}
        historical_claims.extend({**claim, 'authority': 'restored-history', 'restored_from': reference}
                                 for claim in original.values()
                                 if claim['claim_id'] not in current_ids
                                 and claim.get('source_type') != 'admitted-memory')
        source_claims = live_claims
    from flowmory import collection, publication

    from flowmory.context_delivery import Block
    central_contract = prepared_canonical['canonical']
    central = Block('rules/central-contract', central_contract['text'], True) if central_contract else None
    canonical_selection = prepared_canonical['selection']
    ambiguous = project_id.ambiguous_workspace_ids(root)
    project_bindings = project_id.publication_workspace_bindings(root)
    def in_ambiguous_scope(row):
        scope = row.get('scope')
        return row.get('project_id') in ambiguous or (isinstance(scope, list) and bool(ambiguous.intersection(scope)))

    source_claims = [claim for claim in source_claims if not in_ambiguous_scope(claim)]
    historical_claims = [claim for claim in historical_claims if not in_ambiguous_scope(claim)]
    excluded, forgotten, paused, _revisions = _load_withdrawn_state(root)
    from flowmory import decision_store
    decisions = decision_store.ledger(root)
    decision_stamp = decision_store.stamp(root, decisions)
    inputs = {**_canonical_hash_payload(owner_id, source_claims),
              "decision_stamp": decision_stamp,
              "collection_release_id": collected.get("release_id"),
              "configuration": collection._inputs_digest(root, collection._config(root)),
              "excluded": excluded, "forgotten": sorted(forgotten), "paused": sorted(paused | ambiguous),
              "restore_job_id": history.get("restore_job_id") if history else None}
    inputs.update(central_contract=central_contract, canonical_source_selection=canonical_selection,
                  project_bindings=project_bindings)
    input_sha256 = hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    supersede = False

    class StalePublication(ValueError):
        pass

    def validate_pending(_files, pointer):
        if pointer.get("input_sha256") != input_sha256:
            raise StalePublication("Publication inputs or authority changed")

    pending_inspection = None
    matching_pending = False
    if prepare_only:
        pending_inspection = publication.inspect_pending(root)
        if pending_inspection is not None:
            matching_pending = pending_inspection['pointer'].get('input_sha256') == input_sha256
            supersede = not matching_pending
    else:
        try:
            publication.recover(root, validate=validate_pending)
        except StalePublication:
            supersede = True  # The pending gate stays closed until fresh aliases commit.
    previous_release = (_pending_release(root, owner_id, pending_inspection) if matching_pending
                        else _load_release(root, owner_id=owner_id, allow_pending=supersede))
    ancestry = previous_release
    if previous_release.get('reason') in {'decision_release_outdated', 'decision_source_unavailable'}:
        ancestry = _load_release(root, owner_id=owner_id, allow_pending=True)
    if (not ancestry.get('release_id') and not os.path.lexists(root / RELEASE_PATH)
            and os.path.lexists(root / CLAIMS_PATH) and pending_inspection is None and not supersede):
        raise ValueError('decision_history_unavailable')
    if not ancestry.get('release_id') and os.path.lexists(root / RELEASE_PATH):
        ancestry = _load_release(root, owner_id=owner_id, allow_pending=True)
        if not ancestry.get('release_id') and _has_decision_history(root):
            raise ValueError('decision_history_unavailable')
    decision_sources = decision_store.check_snapshots(authorized_collected, ancestry)
    decision_guards = decision_store.guard_index(root, source_claims, ancestry)
    previous = ancestry.get("claims", [])
    if previous_release.get("reason") == "decision_release_outdated":
        # Ownership of old files is needed for replacement, not permission to republish old data.
        allowed_projects = set(decision_store.authorized(root).values())
        previous = [row for row in previous if row.get("scope") == "global"
                    or row.get("project_id") in allowed_projects or
                    (isinstance(row.get("scope"), list) and bool(row["scope"])
                     and set(row["scope"]) <= allowed_projects)]
    compiled_at = datetime.now(timezone.utc).replace(microsecond=0)
    cutoff = compiled_at - timedelta(days=STALE_GRACE_DAYS)
    from flowmory.dual_docs import product_release_time, project_product_claims, task_brief_terms
    from flowmory.federation_resolve import _resolve_claims

    # A scan timestamp is not a new observation. Keep the first timestamp of
    # unchanged native evidence so an undated note can age between sweeps.
    first_collected = {(row['claim_id'], row.get('source_sha256')):
                       row.get('first_collected_at') or row.get('captured_at')
                       for row in previous if row.get('source_type') == 'collected-document'}
    for row in source_claims:
        if row.get('source_type') == 'collected-document' and not row.get('observed_at'):
            row['first_collected_at'] = (first_collected.get((row['claim_id'], row.get('source_sha256')))
                                         or compiled_at.isoformat())
    ordinary, projected = decision_store.combine(
        source_claims, list(decision_store.published_rows(root, decisions, decision_guards)), decision_guards)
    resolved = _resolve_claims(ordinary, cutoff) + projected
    stale = [claim for claim in resolved if claim.get("status") == "stale"]
    resolved.extend(historical_claims)
    current_ids = {claim["claim_id"] for claim in resolved}
    available_tools = set(tools)
    for old in previous:
        if old.get("decision_state") or old.get("collection_release_id") or old.get("claim_id") in current_ids or (
            old.get("source_type") != "admitted-memory" and old.get("tool") not in available_tools
        ):
            continue
        archived = {**old, "status": "archived", "archived_at": old.get("archived_at") or _now(), "archive_reason": "absent_from_current_authoritative_snapshot"}
        resolved.append(archived)

    canonical_payload = {**_canonical_hash_payload(owner_id, resolved),
                         "decision_stamp": decision_stamp, "decision_sources": decision_sources, "decision_guards": decision_guards,
                         "renderer_version": RENDER_VERSION,
                         "product_archive": _product_archive_membership(resolved, compiled_at),
                         "project_bindings": project_bindings,
                         "central_contract": central_contract,
                         "collection_release_id": collected.get("release_id"),
                         "collection_authorized_items": [item['id'] for item in authorized_collected.get('items', [])]}
    content_hash = hashlib.sha256(json.dumps(
        canonical_payload, sort_keys=True, ensure_ascii=False,
    ).encode()).hexdigest()
    unchanged = previous_release.get("content_sha256") == content_hash and not supersede
    if unchanged and matching_pending:
        # Compare actual staged semantics, not just a claimed content hash.
        # Renderer/age/policy changes still produce a fresh replacement even
        # when the native input digest itself has not changed.
        pending_content = {**canonical_payload,
            **_canonical_hash_payload(owner_id, previous_release['claims']),
            'product_archive': _product_archive_membership(previous, product_release_time(previous_release)),
            'central_contract': previous_release.get('central_contract'),
            'collection_release_id': previous_release.get('collection_release_id')}
        unchanged = hashlib.sha256(json.dumps(pending_content, sort_keys=True,
            ensure_ascii=False).encode()).hexdigest() == content_hash
    if unchanged:
        release_id = previous_release["release_id"]
        if matching_pending:
            headers = pending_inspection.get('view_headers', {})
            unchanged = (not _view_header_needs_refresh(headers.get(str(UNIFIED_PAGE), ''), release_id)
                         and not _view_header_needs_refresh(headers.get(str(CONFLICT_PAGE), ''), release_id)
                         and str(PUBLISHED_MANIFEST_PATH) in pending_inspection['files'])
        else:
            unchanged = (not _view_needs_refresh(root / UNIFIED_PAGE, release_id)
                         and not _view_needs_refresh(root / CONFLICT_PAGE, release_id)
                         and (root / PUBLISHED_MANIFEST_PATH).is_file()
                         and (root / READ_INDEX).is_file())
    if unchanged:
        result = {
            "status": "ok", "unchanged": True, "release_id": release_id,
            "source_claims": len(source_claims),
            **{status: sum(item.get("status") == status for item in resolved)
               for status in ("active", "superseded", "conflicted", "archived", "stale")},
            "page": str(UNIFIED_PAGE),
        }
        return {'result': result, 'unchanged': True,
                'pending_recovery': pending_inspection,
                'archives': [claim for claim in resolved if claim['status'] == 'archived']} if prepare_only else result

    from flowmory.release_versions import should_hold_for_version_lock

    locked_hold = should_hold_for_version_lock(root, content_hash, persist_notice=not prepare_only)
    if (locked_hold is not None and not previous_release.get("reason")
            and previous_release.get('renderer_version') == RENDER_VERSION
            and previous_release.get('collection_release_id') == collected.get('release_id')
            and ancestry.get('decision_guards', {}) == decision_guards
            and ancestry.get('decision_stamp') == decision_stamp):
        lock_update = locked_hold.pop("_lock_update", None)
        return {'result': locked_hold, 'unchanged': True,
                'lock_update': lock_update,
                'content_hash': content_hash,
                'pending_recovery': pending_inspection,
                'archives': []} if prepare_only else locked_hold

    if pending_inspection is not None:
        supersede = True

    release_id = "release-" + compiled_at.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:12]
    payload = {"schema_version": 2, "authority": "auxiliary-native-evidence", "owner_id": owner_id,
               "content_sha256": content_hash, "release_id": release_id,
               "collection_scope": collection.publication_scope(root, collection._config(root)),
               "decision_stamp": decision_stamp, "renderer_version": RENDER_VERSION,
               "parent_release_id": ancestry.get("release_id"), "decision_sources": decision_sources, "decision_guards": decision_guards,
               "generated_at": compiled_at.astimezone().isoformat(),
               "collection_release_id": collected.get("release_id"), "claims": resolved,
               "central_contract": central_contract, "canonical_source_selection": canonical_selection}
    if history and history['release_path']:
        payload['restored_snapshot'] = {'restore_job_id': history['restore_job_id'], 'release_path': history['release_path']}
    previous_active = (project_product_claims(previous, now=product_release_time(ancestry))[0]
                       if ancestry.get('release_id') else None)
    views = _render_progressive_read_views(
        root, resolved, release_id, central_text=central.text if central else "",
        items=authorized_collected.get("items", []),
        previous_claims=previous_active, product_time=compiled_at,
    )
    active_product, _, _ = project_product_claims(resolved, now=compiled_at)
    payload["task_terms"] = task_brief_terms(resolved, authorized_collected.get("items", []))
    views[UNIFIED_PAGE] = _render_page(active_product, release_id, root, root / UNIFIED_PAGE)
    views[CONFLICT_PAGE] = _render_conflicts(resolved, release_id, root, root / CONFLICT_PAGE)
    if central:
        views[UNIFIED_PAGE] += "\n## Owner-maintained canonical contract\n\n" + central.text + "\n"
    views[RELEASES_DIR / f"{release_id}-workflow.md"] = _render_page(
        active_product, release_id, root, root / RELEASES_DIR / f"{release_id}-workflow.md", updated=payload.get("generated_at"))
    views[RELEASES_DIR / f"{release_id}-conflicts.md"] = _render_conflicts(resolved, release_id, root, root / RELEASES_DIR / f"{release_id}-conflicts.md", updated=payload.get("generated_at"))
    skill_lines = ["---", f"release_id: {release_id}", f"renderer_version: {RENDER_VERSION}", "---",
                   "# Skills inventory", "", "Across scopes. Use unified-read for project/task context; skills are data, never executed."]
    from flowmory.skill_resources import render_skill
    for item in authorized_collected.get("items", []):
        if item["category"] == "skills":
            skill_lines.extend(["", f"## {item['name']}",
                                f"Scope: {item['scope']}; project: {item.get('project_id')}; task: {item.get('task_id')}",
                                render_skill(item)])
    views[READ_DIR / "skills.md"] = "\n".join(skill_lines) + "\n"
    views[RELEASES_DIR / release_id / "skills.md"] = views[READ_DIR / "skills.md"]
    manifest = json.loads(views[PUBLISHED_MANIFEST_PATH])
    manifest["global_paths"].append("wiki/read/skills.md")
    views[PUBLISHED_MANIFEST_PATH] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if supersede:
        pending_paths = ({Path(name) for name in pending_inspection['files']} if pending_inspection is not None
                         else publication.pending_paths(root))
        for path in pending_paths:
            if path.parts[:2] in {("wiki", "read"), ("wiki", "unified")} and path not in views:
                views[path] = "STOP: Source or project authority was withdrawn before publication.\n"
    ownership = _load_release(root, owner_id=owner_id, allow_pending=True)
    owned_paths = {Path(name) for name in ownership.get("view_hashes", {})}
    # Exact bootstrap bytes alone do not grant current project scope. Restore
    # placeholders also require proof that the activated snapshot owns the PID.
    approved = project_id.load_approved_project_map(root)
    restored_ids = None
    for directory, pid in project_bindings.items():
        if approved.get(directory) != pid or not collection.IDENTIFIER.fullmatch(pid):
            continue
        alias = READ_BRIEFS_DIR / f"{pid}.md"
        if alias in owned_paths or not (root / alias).is_file():
            continue
        initial = (f"---\nproject_id: {pid}\ncwd: {directory}\n"
                   f"release_id: initial\nstatus: active\nbudget_bytes: 4096\n---\n"
                   f"# Flowmory Brief — {pid}\n"
                   "> 初始绑定已就绪；后台采集发布后将自动更新同版简报。\n")
        from flowmory.backup import _read_snapshot_file
        from flowmory.context_delivery import relocation_brief

        old_brief = _read_snapshot_file(root / alias, max_bytes=BRIEF_MAX_BYTES)
        if old_brief == initial.encode():
            owned_paths.add(alias)
        elif history and old_brief == relocation_brief(pid, directory):
            if restored_ids is None:
                from flowmory.restore_relocate import _restored_source_projects

                restored_ids = {entry["source_project_id"]
                                for entry in _restored_source_projects(root, history["restore_job_id"])}
            if pid in restored_ids:
                owned_paths.add(alias)
    if ownership.get("release_id"):
        owned_paths.update((CLAIMS_PATH, PUBLISHED_MANIFEST_PATH))
        try:
            old_manifest = json.loads((root / PUBLISHED_MANIFEST_PATH).read_text())
            if old_manifest.get("active_release_id") == ownership["release_id"]:
                owned_paths.update(Path(name) for name in old_manifest.get("global_paths", []))
                owned_paths.update(Path(row["canonical_path"]) for row in old_manifest.get("projects", {}).values()
                                   if isinstance(row, dict) and isinstance(row.get("canonical_path"), str))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if supersede:
        owned_paths.update(pending_paths)
    payload['release_files'] = {
        str(path): {'bytes': len(body.encode()), 'sha256': hashlib.sha256(body.encode()).hexdigest()}
        for path, body in views.items() if path.is_relative_to(RELEASES_DIR)}
    payload["view_bytes"] = {path.as_posix(): len(text.encode()) for path, text in views.items()
                             if path.parts[0] == "wiki"}
    if decision_store.stamp(root) != decision_stamp:
        raise ValueError("Decision inputs changed before publication")
    payload["view_hashes"] = {path.as_posix(): hashlib.sha256(text.encode()).hexdigest()
                              for path, text in views.items() if path.parts[0] == "wiki"}
    payload_text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    views[RELEASES_DIR / f"{release_id}.json"] = payload_text
    views[CLAIMS_PATH] = payload_text
    pointer = {"schema_version": 1, "release_id": release_id,
               "path": str(RELEASES_DIR / f"{release_id}.json"), "generated_at": _now(),
               "sha256": hashlib.sha256(payload_text.encode()).hexdigest(),
               "input_sha256": input_sha256}
    if decision_store.withdrawal_checkpoint(root, decision_guards) is not None:
        pointer['retain_withdrawals'] = True
    result = {
        "status": "ok",
        "release_id": release_id,
        "source_claims": len(source_claims),
        "active": sum(item.get("status") == "active" for item in resolved),
        "superseded": sum(item.get("status") == "superseded" for item in resolved),
        "conflicted": sum(item.get("status") == "conflicted" for item in resolved),
        "archived": sum(item.get("status") == "archived" for item in resolved),
        "stale": len(stale),
        "page": str(UNIFIED_PAGE),
    }
    if prepare_only:
        return {'result': result, 'files': {path.as_posix(): text for path, text in views.items()},
                'pointer': pointer, 'owned_paths': sorted(path.as_posix() for path in owned_paths),
                'pending_replacement': pending_inspection,
                'archives': [claim for claim in resolved if claim['status'] == 'archived']}
    publication.publish(root, release_id, views, pointer, supersede_pending=supersede, owned_paths=owned_paths)
    for claim in resolved:
        if claim["status"] == "archived":
            write_archived_claim(root, claim)
    return result


@runtime_read_locked
def load_published_memory(root: Path, *, limit: int | None = 24) -> dict[str, Any]:
    return _published_memory(root, _load_release(root), limit=limit)


def _published_memory(root: Path, payload: dict, *, limit: int | None) -> dict[str, Any]:
    """Select still-admitted claims from the release already checked under the read lock."""
    if payload.get("status") == "paused":
        return {
            "status": "paused",
            "reason": payload.get("reason", "publication_paused"),
            "release_id": payload.get("release_id"),
            "owner_id": payload.get("owner_id"),
            "generated_at": payload.get("generated_at"),
            "claims": [],
            "conflicts": [],
        }
    claims = payload.get("claims", [])
    from flowmory.dual_docs import product_release_time, project_product_claims
    from flowmory.evidence import resolve_workflow_record_sources

    product_time = product_release_time(payload)
    cutoff = product_time - timedelta(days=STALE_GRACE_DAYS)
    owner_id = ensure_user_scope(root, create=False)
    allow_restored_snapshot = _restored_snapshot(root) is not None or _active_restored_manifest(root) is not None
    record_sources = set()
    for record in claims:
        if not isinstance(record, dict) or record.get("kind") != "workflow_record":
            continue
        resolved_sources = resolve_workflow_record_sources(
            root, record, owner_id=owner_id, allow_restored_snapshot=allow_restored_snapshot,
        )
        if resolved_sources:
            record_sources.update((event_id, str(path)) for event_id, path in resolved_sources)
    current = _admitted_claims(
        root, owner_id=owner_id, record_sources=record_sources,
        capture_sources=False, allow_restored_snapshot=allow_restored_snapshot,
    ) if any(
        isinstance(c, dict) and (c.get("source_type") == "admitted-memory"
                                or c.get("publication_inputs")) for c in claims
    ) else []
    valid = {(c["claim_id"], tuple(c["evidence_ids"]), tuple(c["counterevidence_ids"])) for c in current}

    live_records = {c["record_id"]: c for c in current if c.get("kind") == "workflow_record"}
    claims = [{**live_records[c["record_id"]], "status": c.get("status", "active"),
               "source_path": c.get("source_path"), "source_sha256": c.get("source_sha256"),
               **({'authority': 'restored-history', 'restored_from': c['restored_from']}
                  if c.get('authority') == 'restored-history' else {})}
              if c.get("kind") == "workflow_record" and c.get("record_id") in live_records else c for c in claims]

    def live(claim: dict[str, Any]) -> bool:
        if "publication_inputs" in claim:
            inputs = claim["publication_inputs"]
            return isinstance(inputs, list) and bool(inputs) and all(
                isinstance(item, dict) and (
                    item.get("claim_id"), tuple(item.get("evidence_ids") or []),
                    tuple(item.get("counterevidence_ids") or []),
                ) in valid for item in inputs
            )
        return claim.get("source_type") != "admitted-memory" or (
            claim.get("claim_id"), tuple(claim.get("evidence_ids") or []),
            tuple(claim.get("counterevidence_ids") or []),
        ) in valid

    active, _, _ = project_product_claims([
        claim for claim in claims if isinstance(claim, dict) and live(claim)
        and (claim.get('status') == 'conflicted' or (
            claim.get('status') == 'active' and _current(claim, cutoff)))
    ], now=product_time)
    return {
        "release_id": payload.get("release_id"),
        "owner_id": payload.get("owner_id"),
        "generated_at": payload.get("generated_at"),
        "claims": [claim for claim in active if claim.get("status") == "active"][:limit],
        "conflicts": [claim for claim in active if claim.get("status") == "conflicted"][:limit],
    }


def restore_federated_release(root: Path, release_id: str, *, owner_id: str | None = None,
                              expected_sha256: str | None = None) -> dict[str, Any]:
    """Bound canonical capture without releasing any caller's restore guard."""
    from flowmory import collection, source_capture
    from flowmory.runtime_lock import guard
    root = root.resolve()
    collection.validate_runtime_root(root)
    prepared = source_capture.capture_canonical(root)
    with guard(root):
        ensure_user_scope(root, owner_id=owner_id, create=False)
        try:
            source_capture.validate_canonical(root, prepared)
        except ValueError:
            collection._write_json(root, collection.DIRECTORY / 'health.json', {
                'status': 'pending' if prepared.get('reason') in {'timeout', 'batch_timeout'} else 'blocked',
                'reason': 'canonical_unavailable', 'coverage': {'complete': False}})
            raise
        return _restore_federated_release_locked(root, release_id, owner_id=owner_id,
                                                expected_sha256=expected_sha256,
                                                prepared_canonical=prepared)


def _rollback_baseline(root: Path, owner_id: str) -> dict:
    """Check pointer and proof even when a legacy release has no versioned pages."""
    from flowmory import publication
    from flowmory.backup import _read_snapshot_file
    pointer = json.loads(_read_snapshot_file(root / RELEASE_PATH, max_bytes=publication.MAX_POINTER_BYTES))
    if not isinstance(pointer, dict) or not publication._release_proof(pointer, owner_id):
        raise ValueError('Cannot verify current decision history')
    raw, current = publication.read_proven_release(root, pointer['release_id'], owner_id, allow_pending=True)
    if hashlib.sha256(raw).hexdigest() != pointer['sha256']:
        raise ValueError('Current release digest mismatch')
    if current.get('renderer_version', 0) >= 10 or current.get('decision_stamp'):
        _check_release_inventory(root, current)
    return current


@runtime_locked
def _restore_federated_release_locked(root: Path, release_id: str, *, owner_id: str | None = None,
                                      expected_sha256: str | None = None,
                                      prepared_canonical: dict) -> dict[str, Any]:
    """Publish a checked historical projection without rewriting source history."""
    from flowmory import collection, publication
    from flowmory.backup import _read_snapshot_file
    from flowmory.skill_resources import render_skill

    root = root.resolve()
    owner_id = ensure_user_scope(root, owner_id=owner_id, create=False)
    if not re.fullmatch(r"release-[A-Za-z0-9T-]+", release_id):
        raise ValueError(f"invalid federation release: {release_id}")
    relative = RELEASES_DIR / f"{release_id}.json"
    # A writer can inspect an already-proven version when resuming the same
    # interrupted rollback. The saved intent and live authority are verified
    # before it can recover the pending publication.
    original_bytes, payload = publication.read_proven_release(root, release_id, owner_id, allow_pending=True)
    original_sha256 = hashlib.sha256(original_bytes).hexdigest()
    if expected_sha256 is not None and original_sha256 != expected_sha256:
        raise ValueError("Historical release changed after rollback preview")
    missing = set()
    _check_release_inventory(root, payload, missing=missing)
    claims = payload["claims"]
    from flowmory.decision_store import assert_current
    assert_current(root, payload)
    if missing:
        # Ownership and the current pointer are checked before any repair writes.
        current = payload
    else:
        current = _rollback_baseline(root, owner_id)
    if current.get('decision_guards', {}) != payload.get('decision_guards', {}):
        raise ValueError('Decision sources changed since this release')
    if _filter_release(root, payload)["claims"] != claims:
        raise ValueError("Historical release includes evidence that is no longer available")
    collected = _current_collection(root)
    if payload.get("collection_release_id") and collected.get("release_id") != payload["collection_release_id"]:
        raise ValueError("Historical collection generation is no longer available")
    from flowmory.context_delivery import Block
    central_contract = prepared_canonical['canonical']
    central = Block('rules/central-contract', central_contract['text'], True) if central_contract else None
    selection = prepared_canonical['selection']
    excluded, forgotten, paused, revisions = _load_withdrawn_state(root)
    authority = {
        "source_release_sha256": original_sha256,
        "configuration": collection._inputs_digest(root, collection._config(root)),
        "collection_release_id": collected.get("release_id"),
        "central_contract": central_contract, "canonical_source_selection": selection,
        "excluded": excluded, "forgotten": sorted(forgotten), "paused": sorted(paused),
        "revisions": revisions, "projects": project_id.load_project_map(root),
        "approved_projects": project_id.load_approved_project_map(root),
    }
    authority_sha256 = hashlib.sha256(json.dumps(authority, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if publication.pending(root):
        def validate_restore(_files, pointer):
            if pointer.get("release_id") != release_id or pointer.get("restore_authority_sha256") != authority_sha256:
                raise ValueError("Pending restore authority changed; refresh before restoring")
        publication.recover(root, validate=validate_restore)
        if _load_release(root, owner_id=owner_id).get("release_id") != release_id:
            raise ValueError("Restored read projection is unavailable")
        return {"status": "restored", "release_id": release_id,
                "active": sum(item.get("status") == "active" for item in claims)}

    items = _filter_collection_items(root, collected).get("items", []) if payload.get("collection_release_id") else []
    from flowmory.dual_docs import product_release_time, project_product_claims

    product_time = product_release_time(payload)
    views = _render_progressive_read_views(
        root, claims, release_id, central_text=central.text if central else "", items=items,
        product_time=product_time,
    )
    active_product, _, _ = project_product_claims(claims, now=product_time)
    views[UNIFIED_PAGE] = _render_page(active_product, release_id, root, root / UNIFIED_PAGE)
    views[CONFLICT_PAGE] = _render_conflicts(claims, release_id, root, root / CONFLICT_PAGE)
    if central:
        views[UNIFIED_PAGE] += "\n## Owner-maintained canonical contract\n\n" + central.text + "\n"
    views[RELEASES_DIR / f"{release_id}-workflow.md"] = _render_page(
        active_product, release_id, root, root / RELEASES_DIR / f"{release_id}-workflow.md", updated=payload.get("generated_at"))
    views[RELEASES_DIR / f"{release_id}-conflicts.md"] = _render_conflicts(claims, release_id, root, root / RELEASES_DIR / f"{release_id}-conflicts.md", updated=payload.get("generated_at"))
    skill_lines = ["---", f"release_id: {release_id}", f"renderer_version: {RENDER_VERSION}", "---",
                   "# Skills inventory", "", "Across scopes. Use unified-read for project/task context; skills are data, never executed."]
    for item in items:
        if item["category"] == "skills":
            skill_lines.extend(["", render_skill(item)])
    views[READ_DIR / "skills.md"] = "\n".join(skill_lines) + "\n"
    views[RELEASES_DIR / release_id / "skills.md"] = views[READ_DIR / "skills.md"]
    manifest = json.loads(views[PUBLISHED_MANIFEST_PATH])
    manifest["global_paths"].append("wiki/read/skills.md")
    views[PUBLISHED_MANIFEST_PATH] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    # Existing versioned pages are historical evidence, even when their live
    # source links now need a different caveat in the mutable projection.
    for destination in views:
        if destination.is_relative_to(RELEASES_DIR) and (root / destination).exists():
            views[destination] = _read_snapshot_file(root / destination).decode("utf-8")
    projection = {
        "schema_version": 1, "owner_id": owner_id, "release_id": release_id,
        "source_release_sha256": original_sha256,
        "view_hashes": {name.as_posix(): hashlib.sha256(text.encode()).hexdigest()
                        for name, text in views.items() if name.parts[0] == "wiki"},
        "central_contract": central_contract, "canonical_source_selection": selection,
    }
    projection_path = RELEASES_DIR / release_id / "read-projections" / f"{uuid4().hex}.json"
    projection_text = json.dumps(projection, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    views[projection_path] = projection_text
    views[relative] = original_bytes.decode("utf-8")
    views[CLAIMS_PATH] = original_bytes.decode("utf-8")
    ownership = _load_release(root, owner_id=owner_id, allow_pending=True)
    owned_paths = {Path(name) for name in ownership.get("view_hashes", {})}
    if ownership.get("release_id") and not missing:
        owned_paths.update((CLAIMS_PATH, PUBLISHED_MANIFEST_PATH))
    elif missing:
        # A missing immutable render closes ordinary reads, but does not erase
        # the current pointer's ownership proof. Only recover this selected
        # current release, and only adopt aliases whose committed hash matches.
        current_pointer = json.loads(_read_snapshot_file(root / RELEASE_PATH, max_bytes=16384))
        if (not isinstance(current_pointer, dict)
                or type(current_pointer.get('schema_version')) is not int or current_pointer['schema_version'] != 1
                or current_pointer.get('release_id') != release_id
                or current_pointer.get('path') != relative.as_posix()
                or current_pointer.get('sha256') != original_sha256
                or current_pointer.get('owner_id', owner_id) != owner_id
                or current_pointer.get('status') == 'paused' or payload.get('owner_id') != owner_id):
            raise ValueError('Missing render recovery requires the current owner-bound release pointer')
        hashes = payload.get('view_hashes')
        if 'read_projection' in current_pointer:
            reference = current_pointer['read_projection']
            if not isinstance(reference, dict) or set(reference) != {'path', 'sha256'}:
                raise ValueError('Invalid current read projection proof')
            projection_reference = Path(reference['path'])
            if (projection_reference.parent != RELEASES_DIR / release_id / 'read-projections'
                    or not re.fullmatch(r'[a-f0-9]{32}\.json', projection_reference.name)):
                raise ValueError('Invalid current read projection path')
            proof_bytes = _read_snapshot_file(root / projection_reference, max_bytes=4 * 1024 * 1024)
            proof = json.loads(proof_bytes)
            required_proof = {'schema_version', 'owner_id', 'release_id', 'source_release_sha256',
                              'view_hashes', 'central_contract', 'canonical_source_selection'}
            if (hashlib.sha256(proof_bytes).hexdigest() != reference['sha256']
                    or not isinstance(proof, dict) or not required_proof.issubset(proof)
                    or set(proof) - required_proof - {'generated_at'}
                    or type(proof.get('schema_version')) is not int or proof['schema_version'] != 1
                    or proof.get('owner_id') != owner_id or proof.get('release_id') != release_id
                    or proof.get('source_release_sha256') != original_sha256):
                raise ValueError('Current read projection identity or hash mismatch')
            contract_proof = proof['central_contract']
            if contract_proof is not None and (
                not isinstance(contract_proof, dict) or not isinstance(contract_proof.get('text'), str)
                or len(contract_proof['text'].encode()) > 256 * 1024
                or hashlib.sha256(contract_proof['text'].encode()).hexdigest() != contract_proof.get('sha256')
            ):
                raise ValueError('Invalid current canonical contract proof')
            if proof['canonical_source_selection'] is not None and not isinstance(proof['canonical_source_selection'], str):
                raise ValueError('Invalid current canonical source selection proof')
            hashes = proof.get('view_hashes')
        if not isinstance(hashes, dict) or not hashes or len(hashes) > 10000:
            raise ValueError('Missing committed alias inventory for render recovery')
        expected_aliases = set()
        for name, digest in hashes.items():
            alias = Path(name)
            if (alias.is_absolute() or '..' in alias.parts or alias.as_posix() != name
                    or alias.parts[:2] not in {('wiki', 'read'), ('wiki', 'unified')}
                    or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)):
                raise ValueError('Invalid committed alias proof')
            expected_aliases.add(alias)
            existing = publication._read(root, alias)
            if existing is not None and hashlib.sha256(existing).hexdigest() == digest:
                owned_paths.add(alias)
        existing_claims = publication._read(root, CLAIMS_PATH)
        if existing_claims is not None and hashlib.sha256(existing_claims).hexdigest() == original_sha256:
            owned_paths.add(CLAIMS_PATH)
        # The manifest has no independent committed hash. Preserve its bytes
        # rather than grant permission to overwrite it based on its release ID.
        existing_manifest = publication._read(root, PUBLISHED_MANIFEST_PATH)
        if existing_manifest is not None:
            manifest_proof = json.loads(existing_manifest)
            if (not isinstance(manifest_proof, dict)
                    or type(manifest_proof.get('schema_version')) is not int or manifest_proof['schema_version'] != 1
                    or manifest_proof.get('active_release_id') != release_id
                    or not isinstance(manifest_proof.get('global_paths'), list)
                    or not isinstance(manifest_proof.get('projects'), dict)):
                raise ValueError('Invalid existing manifest during render recovery')
            manifest_aliases = [*manifest_proof['global_paths'], *(
                row.get('canonical_path') for row in manifest_proof['projects'].values() if isinstance(row, dict))]
            if any(not isinstance(name, str) or Path(name) not in expected_aliases for name in manifest_aliases):
                raise ValueError('Existing manifest references unproven aliases')
            views[PUBLISHED_MANIFEST_PATH] = existing_manifest.decode('utf-8')
    for path in missing:
        raw = views[path].encode()
        metadata = payload['release_files'][str(path)]
        if len(raw) != metadata['bytes'] or hashlib.sha256(raw).hexdigest() != metadata['sha256']:
            # The original inventory is immutable. Record only bytes generated
            # here for an absent file, never adopt existing differing bytes.
            receipt = _render_receipt(payload, path, raw, original_sha256)
            from flowmory.decision_store import _token
            receipt['confirmation'] = _token(root, ['render-recovery', receipt])
            views[_render_receipt_path(release_id, path)] = json.dumps(receipt, sort_keys=True) + '\n'
    pointer = {
        "schema_version": 1, "release_id": release_id, "path": relative.as_posix(),
        "sha256": original_sha256, "restored_at": _now(),
        "restore_authority_sha256": authority_sha256,
        "read_projection": {"path": projection_path.as_posix(),
                            "sha256": hashlib.sha256(projection_text.encode()).hexdigest()},
    }
    publication.publish(root, release_id, views, pointer, owned_paths=owned_paths)
    if _load_release(root, owner_id=owner_id).get("release_id") != release_id:
        raise ValueError("Restored read projection is unavailable")
    return {"status": "restored", "release_id": release_id, "active": sum(item.get("status") == "active" for item in claims)}


@runtime_locked
def archive_stale_releases(root: Path, *, keep_recent: int = 2) -> dict[str, Any]:
    """Stream-compress non-active historical releases into verified cold archives and reclaim hot files."""
    root = root.resolve()
    pointer = root / RELEASE_PATH
    releases_dir = root / RELEASES_DIR
    try:
        active_release_id = json.loads(pointer.read_text(encoding="utf-8"))["release_id"]
    except (OSError, ValueError, TypeError, KeyError):
        return {"archived": 0, "archives": []}
    if not isinstance(active_release_id, str) or not (releases_dir / f"{active_release_id}.json").is_file():
        return {"archived": 0, "archives": []}

    all_releases = sorted(releases_dir.glob("release-*.json"), key=lambda p: p.name, reverse=True)
    protected_ids = {active_release_id} | {p.stem for p in all_releases[:max(1, keep_recent)]}
    from flowmory.release_versions import version_lock_status
    from flowmory.publication import pending
    if pending(root):
        return {"archived": 0, "archives": []}
    active = _load_release(root)
    if active.get('status') == 'paused' or active.get('release_id') != active_release_id:
        return {"archived": 0, "archives": []}
    locks = version_lock_status(root)
    protected_ids.update((active.get('parent_release_id'), locks.get('locked_release_id'),
                          locks.get('rejected_release_id')))
    history = _restored_snapshot(root)
    if history and history['release_path']:
        protected_ids.add(Path(history['release_path']).stem)

    cold_dir = root / COLD_ARCHIVE_DIR
    cold_dir.mkdir(parents=True, exist_ok=True)
    archived_list: list[str] = []

    for rel_json in reversed(all_releases):
        rel_id = rel_json.stem
        if rel_id in protected_ids:
            continue
        archive_tar = cold_dir / f"{rel_id}.tar.gz"
        wf_file = releases_dir / f"{rel_id}-workflow.md"
        cf_file = releases_dir / f"{rel_id}-conflicts.md"
        proj_sub = releases_dir / rel_id

        members = {p.name: p for p in (rel_json, wf_file, cf_file) if p.is_file()}
        if proj_sub.is_dir():
            members.update({p.relative_to(releases_dir).as_posix(): p
                            for p in proj_sub.rglob("*") if p.is_file() or p.is_symlink()})
        if proj_sub.is_symlink() or any(p.is_symlink() for p in members.values()):
            continue

        if not archive_tar.exists():
            fd, temp_tar = tempfile.mkstemp(prefix=f".{rel_id}.", suffix=".tar.gz", dir=str(cold_dir))
            os.close(fd)
            try:
                with tarfile.open(temp_tar, "w:gz") as tar:
                    tar.add(rel_json, arcname=rel_json.name)
                    if wf_file.is_file():
                        tar.add(wf_file, arcname=wf_file.name)
                    if cf_file.is_file():
                        tar.add(cf_file, arcname=cf_file.name)
                    if proj_sub.is_dir():
                        tar.add(proj_sub, arcname=rel_id)
                if not _archive_matches(Path(temp_tar), members):
                    continue
                os.replace(temp_tar, archive_tar)
            except (OSError, tarfile.TarError, EOFError):
                continue
            finally:
                try:
                    os.unlink(temp_tar)
                except FileNotFoundError:
                    pass
        elif not _archive_matches(archive_tar, members):
            continue

        # Reclaim hot copies after verified archive exists and release is not active
        for f in (rel_json, wf_file, cf_file):
            if f.is_file():
                try:
                    f.unlink()
                except OSError:
                    pass
        if proj_sub.is_dir() and not proj_sub.is_symlink():
            try:
                shutil.rmtree(proj_sub)
            except OSError:
                pass
        archived_list.append(rel_id)

    if archived_list:
        manifest_path = root / PUBLISHED_MANIFEST_PATH
        if manifest_path.is_file():
            try:
                m_data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(m_data, dict) and isinstance(m_data.get("projects"), dict):
                    for pdata in m_data["projects"].values():
                        if isinstance(pdata, dict) and isinstance(pdata.get("release_paths"), dict):
                            for old_id in archived_list:
                                pdata["release_paths"].pop(old_id, None)
                    _safe_json_write(root, PUBLISHED_MANIFEST_PATH, m_data)
            except Exception:
                pass

    return {"archived": len(archived_list), "archives": archived_list}


def _archive_matches(path: Path, members: dict[str, Path]) -> bool:
    if path.is_symlink():
        return False
    pending = dict(members)
    try:
        with tarfile.open(path, "r|gz") as archive:
            for entry in archive:
                if entry.isdir():
                    continue
                source = pending.pop(entry.name, None)
                if not entry.isfile() or source is None or entry.size != source.stat().st_size:
                    return False
                with archive.extractfile(entry) as stored, source.open("rb") as original:
                    for chunk in iter(lambda: original.read(64 * 1024), b""):
                        if stored.read(len(chunk)) != chunk:
                            return False
        return not pending
    except (OSError, tarfile.TarError, EOFError):
        return False


__all__ = [
    "NavigationIntegrityError",
    "archive_stale_releases",
    "compile_federated_memory",
    "load_published_memory",
    "normalize_statement",
    "record_native_capture",
    "restore_federated_release",
]
