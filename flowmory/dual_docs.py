"""Zero-AI deterministic dual-document polishing, safe deduplication, tiered archiving,
silent change ledger, self-copy guard, and 4-tier per-project brief builder.

All operations are strictly deterministic (no LLM calls) and preserve source provenance,
negations, numbers, paths, commands, and protected workflow hard rules.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flowmory.privacy import redact_text
from flowmory.federation_resolve import (
    applicability_fields, claim_delivery_role, claim_evidence_kind, claim_section_roles,
    normalize_statement, render_applicability,
)
from flowmory.delivery_plan import Block
from flowmory.state_io import parse_iso

OWNED_DOC_MARKER = "<!-- FLOWMORY-OWNED-DOC:V1 -->"
COMPANION_OWNED_MARKER = "<!-- FLOWMORY-COMPANION:OWNED -->"
COLLECTION_OWNED_MARKER = "<!-- FLOWMORY-COLLECTION:OWNED -->"

DEFAULT_STALE_DAYS = 60
TASK_PROMPT_MAX_CHARS = 8192
_TASK_STOP_WORDS = frozenset({
    "the", "and", "for", "that", "with", "this", "from", "what", "are",
    "not", "use", "can", "you", "must", "has", "but", "its", "will",
})

_NEGATION_RE = re.compile(
    r"(?:不[要得能准许再敢应可]|禁止|严禁|切勿|绝不|决不|勿|别|没有|未曾|并非|非"
    r"|\b(?:no|not|never|don't|dont|doesn't|doesnt|didn't|didnt|won't|wont|"
    r"can't|cant|cannot|shouldn't|shouldnt|mustn't|mustnt|without|avoid|forbid|prohibit)\b)",
    re.IGNORECASE,
)
_PHASES = tuple(re.compile(pattern, re.I) for pattern in (
    r"接手|接续|交接|切换工具|\b(?:resume|handoff|take over)\b",
    r"编码|开发|实现|修改代码|重构|\b(?:implement|coding|develop|refactor)\b",
    r"修复|排错|排查|调试|\b(?:bugfix|debug|fix|repair|bug)\b",
    r"部署|上线|发版|发布|\b(?:deploy(?:ment)?|release|publish)\b",
    r"验收|验证|复测|测试|\b(?:verify|validation|acceptance|tests?|testing)\b",
))


def _phases(text: str) -> set[int]:
    """Conservative ranking hint only. Never change scope or instruction authority."""
    return {i for part in re.split(r"[,，。！？.!?;；\n]", text)
            if not _NEGATION_RE.search(part) and "不" not in part
            for i, pattern in enumerate(_PHASES) if pattern.search(part)}


_NUMBER_OR_CODE_RE = re.compile(
    r"`[^`]+`|/[^\s,;，；]+|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|\b\d+(?:\.\d+)*\b"
)
_LONG_TERM_TYPES = frozenset({"preference", "decision", "policy", "constraint", "requirement", "security-rule"})
_LONG_TERM_HEADINGS = frozenset({
    "偏好", "用户偏好", "规则", "硬约束", "约束", "决定", "决策", "目标", "工作流",
    "preferences", "user preferences", "rules", "constraints", "decisions", "decision",
    "policy", "goals", "workflow", "workflows",
})


def is_flowmory_owned_text(text: str) -> bool:
    """Return True if text carries a Flowmory self-generated ownership watermark."""
    if not isinstance(text, str) or not text:
        return False
    head = text[:512]
    return (
        OWNED_DOC_MARKER in head
        or COMPANION_OWNED_MARKER in head
        or COLLECTION_OWNED_MARKER in head
    )


def polish_statement(text: str) -> str:
    """Clean stray whitespace, empty lines, and redundant presentation wrappers without altering meaning."""
    if not isinstance(text, str):
        return ""
    # Normalize line endings and strip trailing spaces per line.
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    # Collapse runs of multiple blank lines into at most one blank line.
    collapsed: list[str] = []
    blank_run = 0
    for line in lines:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1 and collapsed:
                collapsed.append("")
        else:
            blank_run = 0
            collapsed.append(line)
    while collapsed and not collapsed[-1].strip():
        collapsed.pop()
    cleaned = "\n".join(collapsed).strip()
    # For single-line statements, collapse internal multi-spaces outside backticks.
    if "\n" not in cleaned and "`" not in cleaned:
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned


def _strip_safe_wrappers(text: str) -> str:
    """Strip only decorative markdown wrappers and trailing punctuation."""
    value = polish_statement(text)
    # Remove outer bold/italic wrappers like **text** or __text__.
    value = re.sub(r"(?<!\w)(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", value)
    # Collapse whitespace to single spaces.
    value = re.sub(r"\s+", " ", value).strip()
    # Strip trailing sentence punctuation only.
    value = value.rstrip(" .!?;:。！？；：")
    return value


def safe_dedup_key(statement: str) -> str:
    """Compute a conservative deduplication key.

    Merges ONLY when core wording, all negation words, all numbers/ports/versions,
    and all code/path tokens match identically. Never merges opposite-polarity or
    different-number statements.
    """

    stripped = _strip_safe_wrappers(statement)
    # Extract exact negation tokens in order (lowercased for English, exact for Chinese).
    negations = tuple(m.group(0).casefold() for m in _NEGATION_RE.finditer(stripped))
    # Extract exact code/path/number tokens in order (case-sensitive).
    literals = tuple(m.group(0) for m in _NUMBER_OR_CODE_RE.finditer(stripped))
    # Use federation's exact technical-token rules for the prose comparison.
    core = normalize_statement(stripped)
    material = f"core={core}\nneg={negations}\nlit={literals}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _scope_key(claim: dict[str, Any]) -> str:
    scope = claim.get("scope")
    if scope == "global":
        return "global"
    if isinstance(scope, list):
        return "projects:" + ",".join(sorted(str(x) for x in scope))
    if scope == "project" and claim.get("project_id"):
        return f"project:{claim['project_id']}"
    if scope == "task" and claim.get("project_id") and claim.get("task_id"):
        return f"task:{claim['project_id']}:{claim['task_id']}"
    return f"other:{scope}"


def is_decision_claim(claim: dict[str, Any]) -> bool:
    declared_type = str((claim.get("source_metadata") or {}).get("type") or "").strip().casefold()
    return claim.get("kind") == "decision" or declared_type == "decision" or any(
        str(h).strip().casefold() in {"decisions", "decision", "决定", "决策"}
        for h in claim.get("section") or ()
    )


def _claim_category(claim: dict[str, Any]) -> str:

    if claim.get("authority") == "restored-history":
        return "memory"
    role = claim_delivery_role(claim)
    kind = claim_evidence_kind(claim) if role != "history" else "observation"
    procedure = claim.get("kind") in {"workflow", "workflow_record"} or bool(claim.get("workflow_steps"))
    rule = kind == "desired" and role == "current" and not is_decision_claim(claim)
    return "workflow" if (procedure or rule) else "memory"


def safe_deduplicate_claims(claims: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Merge strictly equivalent claims within the same scope & category, combining provenance."""

    grouped: dict[tuple[str, ...], dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    merge_events: list[dict[str, Any]] = []

    for claim in claims:
        if not isinstance(claim, dict):
            continue
        status = str(claim.get("status") or "active")
        if claim.get("decision_state"):
            rows.append(dict(claim))
            continue
        # Never merge conflicted or historical-restored items silently.
        if status == "conflicted" or claim.get("authority") == "restored-history":
            rows.append({**claim, "statement": polish_statement(str(claim.get("statement") or ""))})
            continue

        stmt = polish_statement(str(claim.get("statement") or ""))
        method = {field: claim[field] for field in (
            "kind", "workflow_trigger", "workflow_phases", "workflow_roles", "workflow_steps",
            "workflow_preconditions", "workflow_exceptions",
            "workflow_verification", "workflow_skill_references", "trigger", "steps", "preconditions",
            "exceptions", "verification", "skill_references", "skill_ref", "context", "record_id",
            "goals", "decisions", "changes", "risks", "open_questions", "alignment_status", "alignment_detail",
        ) if claim.get(field)}
        key = (
            _scope_key(claim),
            _claim_category(claim),
            status,
            str(claim.get("source_type") or ""),
            claim_delivery_role(claim),
            claim_evidence_kind(claim),
            json.dumps([applicability_fields(claim), method], ensure_ascii=False, sort_keys=True),
            safe_dedup_key(stmt),
        )
        if key not in grouped:
            entry = {**claim, "statement": stmt}
            if claim.get("provenance"):
                entry["provenance"] = list(claim["provenance"])
            grouped[key] = entry
            rows.append(entry)
        else:
            existing = grouped[key]
            existing["required"] = bool(existing.get("required") or claim.get("required"))
            existing_prov = list(existing.get("provenance") or [dict(existing)])
            new_prov = list(claim.get("provenance") or [claim])
            seen_prov = {
                (p.get("tool"), p.get("source_id") or p.get("source_path") or p.get("source_label"),
                 p.get("line"), p.get("source_sha256"))
                for p in existing_prov if isinstance(p, dict)
            }
            for p in new_prov:
                if not isinstance(p, dict):
                    continue
                sig = (p.get("tool"), p.get("source_id") or p.get("source_path") or p.get("source_label"),
                       p.get("line"), p.get("source_sha256"))
                if sig not in seen_prov:
                    existing_prov.append(p)
                    seen_prov.add(sig)
            existing["provenance"] = existing_prov
            merge_events.append({
                "action": "merged",
                "scope": _scope_key(existing),
                "category": _claim_category(existing),
                "kept": existing["statement"],
                "merged_from": stmt,
                "tools": sorted({str(p.get("tool") or "") for p in existing_prov if isinstance(p, dict) and p.get("tool")}),
            })

    return rows, merge_events


def product_release_time(payload: dict) -> datetime:
    """Use the committed time so aging cannot change what a release delivers."""
    return parse_iso(payload.get("generated_at")) or datetime.now(timezone.utc)


def _is_protected_from_age_archive(claim: dict[str, Any]) -> bool:
    """Workflow hard rules, steps, and long-term preferences are NEVER archived by age."""

    if claim.get("required") or claim.get("is_constraint") or is_decision_claim(claim):
        return True
    if claim.get("kind") in {"workflow", "workflow_record"} or claim.get("workflow_steps"):
        return True
    if claim.get("source_role") == "rule":
        return True
    metadata = claim.get("source_metadata") or {}
    declared_type = str(metadata.get("type") or "").strip().casefold()
    if declared_type in _LONG_TERM_TYPES:
        return True
    headings = {str(h).strip().casefold() for h in (claim.get("section") or ())}
    if headings & _LONG_TERM_HEADINGS:
        return True
    if claim_delivery_role(claim) == "current" and claim_evidence_kind(claim) == "desired":
        return True
    return False


def partition_tiered_archive(
    claims: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separate active claims from superseded/stale archived claims.

    Hard rules, workflow steps, and long-term preferences are never archived solely
    by age; only superseded/archived entries and stale transient observations move to archive.
    """
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    cutoff = current_time - timedelta(days=max(1, int(stale_days)))

    active: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []

    for claim in claims:
        if not isinstance(claim, dict):
            continue
        status = str(claim.get("status") or "active")
        if status in {"superseded", "archived", "stale"}:
            reason = claim.get("archive_reason") or ("superseded" if status == "superseded" else status)
            archived.append({**claim, "archive_reason": reason})
            continue
        if status == "unresolved":
            active.append({**claim, "decision_state": "unresolved", "status": "conflicted", "required": True})
            continue
        if status not in {"active", "conflicted"}:
            continue
        if claim.get("decision_state") or status == "conflicted" or claim.get("authority") == "restored-history":
            active.append(claim)
            continue
        if _is_protected_from_age_archive(claim):
            active.append(claim)
            continue
        # Transient observation: archive if observed/captured timestamp is older than cutoff.
        ts = (
            parse_iso(claim.get("verified_at"))
            or parse_iso(claim.get("observed_at"))
            or parse_iso(claim.get("document_at"))
            or parse_iso(claim.get("first_collected_at"))
            or parse_iso(claim.get("captured_at"))
        )
        if ts is not None and ts < cutoff:
            archived.append({**claim, "archive_reason": f"stale_over_{stale_days}_days"})
        else:
            active.append(claim)

    return active, archived


def project_product_claims(claims: list[dict[str, Any]], *, now: datetime | None = None,
                           stale_days: int = DEFAULT_STALE_DAYS) -> tuple[list[dict], list[dict], list[dict]]:
    """Select publishable claims before merging, so fresh evidence can survive old duplicates."""
    active, archived = partition_tiered_archive(claims, now=now, stale_days=stale_days)
    active, merges = safe_deduplicate_claims(active)
    archived, archive_merges = safe_deduplicate_claims(archived)
    return active, archived, merges + archive_merges


def build_change_ledger_entries(
    previous_claims: list[dict[str, Any]] | None,
    current_claims: list[dict[str, Any]],
    archived_claims: list[dict[str, Any]],
    merge_events: list[dict[str, Any]],
    *,
    timestamp: str | None = None,
) -> list[dict[str, Any]]:
    """Silently build before/after change entries for modifications, merges, and archives."""
    ts = timestamp or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    entries: list[dict[str, Any]] = []

    prev_by_id = {
        str(c.get("claim_id")): c
        for c in (previous_claims or [])
        if isinstance(c, dict) and c.get("claim_id") and c.get("status") in {"active", "conflicted", "unresolved"}
    }
    curr_by_id = {
        str(c.get("claim_id")): c
        for c in current_claims
        if isinstance(c, dict) and c.get("claim_id")
    }

    # Detect newly archived items that were previously active.
    for item in archived_claims:
        cid = str(item.get("claim_id") or "")
        if previous_claims is None or cid in prev_by_id:
            entries.append({
                "timestamp": ts,
                "action": "archived",
                "scope": _scope_key(item),
                "category": _claim_category(item),
                "before": polish_statement(str(item.get("statement") or "")),
                "after": "",
                "reason": str(item.get("archive_reason") or "archived"),
                "tools": sorted({str(item.get("tool") or "")} - {""}),
            })

    # Detect modifications where subject/scope stayed similar or claim_id changed in same scope.
    if prev_by_id:
        for cid, prev in prev_by_id.items():
            if cid not in curr_by_id and prev.get('decision_state'):
                entries.append({"timestamp": ts, "action": "archived", "scope": _scope_key(prev),
                                "category": "memory", "before": cid, "after": "",
                                "reason": "no_longer_deliverable", "tools": []})
            if cid in curr_by_id:
                curr = curr_by_id[cid]
                before_text = polish_statement(str(prev.get("statement") or ""))
                after_text = polish_statement(str(curr.get("statement") or ""))
                if prev.get('decision_state') or curr.get('decision_state'):
                    before_text = f"{prev.get('decision_state')} · {prev.get('source_sha256')}"
                    after_text = f"{curr.get('decision_state')} · {curr.get('source_sha256')}"
                if before_text != after_text:
                    entries.append({
                        "timestamp": ts,
                        "action": "modified",
                        "scope": _scope_key(curr),
                        "category": _claim_category(curr),
                        "before": before_text,
                        "after": after_text,
                        "reason": "source_updated",
                        "tools": sorted({str(curr.get("tool") or "")} - {""}),
                    })

    for ev in merge_events:
        entries.append({
            "timestamp": ts,
            "action": "merged",
            "scope": ev["scope"],
            "category": ev["category"],
            "before": ev["merged_from"],
            "after": ev["kept"],
            "reason": "safe_duplicate_merged",
            "tools": ev["tools"],
        })

    return entries


def render_archive_document(archived_claims: list[dict[str, Any]], release_id: str, renderer_version: int) -> str:
    """Render the separate historical archive document so main docs stay concise."""

    lines = [
        "---",
        f"release_id: {release_id}",
        f"renderer_version: {renderer_version}",
        "---",
        OWNED_DOC_MARKER,
        COMPANION_OWNED_MARKER,
        "# Flowmory Historical Archive",
        "",
        "已取代或超期自动归档的记录；保留完整来源，不占用主文档与启动速查卡篇幅。",
    ]
    if not archived_claims:
        lines.extend(["", "暂无已归档记录。"])
        return "\n".join(lines) + "\n"

    for item in archived_claims:
        stmt = redact_text(polish_statement(str(item.get("statement") or "")))[0]
        scope = _scope_key(item)
        reason = item.get("archive_reason") or item.get("status") or "archived"
        tool = item.get("tool") or "unknown"
        lines.extend([
            "",
            f"- `[{reason}]` ({scope} · {tool}) {stmt}",
        ])
    return "\n".join(lines) + "\n"


def render_change_ledger_document(entries: list[dict[str, Any]], release_id: str, renderer_version: int) -> str:
    """Render the silent before/after change ledger document."""

    lines = [
        "---",
        f"release_id: {release_id}",
        f"renderer_version: {renderer_version}",
        "---",
        OWNED_DOC_MARKER,
        COMPANION_OWNED_MARKER,
        "# Flowmory Change Ledger",
        "",
        "后台静默记录的规则修改、合并与归档前后对比底账。",
    ]
    if not entries:
        lines.extend(["", "本轮无规则变更或归档记录。"])
        return "\n".join(lines) + "\n"

    for entry in entries:
        before = redact_text(entry.get("before") or "")[0]
        after = redact_text(entry.get("after") or "")[0]
        tools = ", ".join(entry.get("tools") or []) or "unknown"
        lines.extend([
            "",
            f"- `[{entry['action']}]` {entry['timestamp']} · {entry['scope']} · {entry['category']} ({tools})",
            f"  - 改前: {before or '（无）'}",
            f"  - 改后: {after or '（已移入归档）'}",
            f"  - 原因: {entry.get('reason') or 'recorded'}",
        ])
    return "\n".join(lines) + "\n"


def task_brief_terms(claims: list[dict], items) -> dict[str, list[str]]:
    """Index optional search terms from this release's existing evidence IDs."""
    from flowmory.query import _tokenize

    # Task matching adapts LWM startup_briefs and startup_reader
    # (MIT, Copyright (c) 2026 Xuan Guo).
    def terms(text: str) -> list[str]:
        return [
            token for token in _tokenize(redact_text(text[:4096])[0])
            if 2 <= len(token) <= 64 and (not token.isascii() or len(token) >= 3)
            and token not in _TASK_STOP_WORDS
        ][:64]

    indexed = {}
    for claim in claims:
        kind = claim_evidence_kind(claim)
        native_project_reference = (
            kind == "observation" and claim.get("source_type") == "collected-document"
            and claim.get("source_role") == "memory"
            and (
                isinstance(claim.get("scope"), list) and bool(claim["scope"])
                or claim.get("scope") == "project" and bool(claim.get("project_id"))
            )
        )
        if (claim.get("status") == "active" and not claim.get("required")
                and claim.get("authority") != "restored-history" and claim_delivery_role(claim) != "history"
                and (kind in {"desired", "verified_fact", "declared_reference"} or native_project_reference)
                and not is_decision_claim(claim)):
            indexed[claim["claim_id"]] = terms(claim["statement"] + "\n" + render_applicability(claim))
    for item in items:
        if item["scope"] == "task" and item["category"] == "memory" and not item.get("required"):
            indexed[item["id"]] = terms(item["text"])
    return indexed


def project_claim_groups(claims: list[dict], pid: str, *, now: datetime | None,
                         stale_days: int = DEFAULT_STALE_DAYS):
    """Keep raw history separate from the current claims used in both views."""
    # Scope strictly to global + requested project_id only (no cross-project leakage).
    scoped = [
        c for c in claims
        if isinstance(c, dict) and (
            c.get("scope") == "global"
            or c.get("scope") == [pid]
            or (c.get("scope") == "project" and c.get("project_id") == pid)
        )
    ]
    active_pool, _, _ = project_product_claims(scoped, now=now, stale_days=stale_days)

    current_claims = [c for c in active_pool if c.get("authority") != "restored-history"]
    active_claims = [c for c in current_claims if c.get("status") == "active"]
    unaligned_claims = [c for c in current_claims if c.get("alignment_status") == "unaligned"]
    conflict_claims = [c for c in current_claims if c.get("status") == "conflicted"]
    return scoped, active_pool, active_claims, unaligned_claims, conflict_claims


def render_project_brief_card(
    pid: str,
    cwd: str,
    claims: list[dict[str, Any]],
    release_id: str,
    *,
    central_text: str = "",
    budget: int = 4096,
    task_items: tuple[dict[str, Any], ...] = (),
    task_prompt: str | None = None,
    task_terms: dict[str, list[str]] | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Render a 4-tier priority, two-column (Workflow + Memory) compact brief card.

    Tier 1: Current project's workflow steps & hard rules (protected, never silently cut)
    Tier 2: Global hard rules & central contract (protected, never silently cut)
    Tier 3: Current project's key decisions & unresolved conflicts (protected)
    Tier 4: Task matches or recent memories, omitted whole if over budget
    """

    _, _, active_claims, unaligned_claims, conflict_claims = project_claim_groups(
        claims, pid, now=now, stale_days=stale_days,
    )

    tier1_project_workflows: list[str] = []
    matched_workflows: list[str] = []
    tier1_project_rules: list[str] = []
    tier2_global_rules: list[str] = [redact_text(polish_statement(central_text))[0]] if central_text.strip() else []
    tier3_decisions_conflicts: list[str] = []
    tier4_memories: list[str] = []
    required_memories: list[str] = []
    ranked_memories: list[tuple[int, str]] = []
    prompt = task_prompt[:TASK_PROMPT_MAX_CHARS].lower() if task_prompt is not None else ""
    phases = _phases(prompt)
    words = set(re.findall(r"[a-z0-9]+", prompt)) - _TASK_STOP_WORDS

    def add_optional(text: str, identifier: str | None = None) -> None:
        if task_prompt is None:
            tier4_memories.append(text)
            return
        if not identifier or not task_terms:
            return
        candidates = task_terms.get(identifier, [])
        if not isinstance(candidates, list) or len(candidates) > 64:
            return
        score = sum(
            len(term) for term in candidates if isinstance(term, str) and 2 <= len(term) <= 64
            and ((term in words and len(term) >= 3) or (not term.isascii() and term in prompt))
        )
        if score:
            ranked_memories.append((score, text))

    for item in task_items:
        line = f"- [{item['task_id']} / {item['category']}] {redact_text(polish_statement(item['text']))[0]}"
        if item["category"] == "workflow":
            tier1_project_workflows.append(line)
        elif item.get("required"):
            required_memories.append(line)
        else:
            add_optional(line, item["id"])

    for c in active_claims:
        is_global = c.get("scope") == "global"
        stmt = redact_text(polish_statement(str(c.get("statement") or "")))[0]
        if condition := render_applicability(c):
            stmt += f" (适用: {redact_text(condition)[0]})"
        history = claim_delivery_role(c) == "history"
        if c.get("kind") in {"workflow", "workflow_record"} or c.get("workflow_steps"):
            _, block = _claim_product(c)
            text = polish_statement(block.text)
            if c.get("preconditions"):
                text += "\nPreconditions: " + str(c["preconditions"])
            rendered = redact_text(text)[0]
            hint = " ".join(c.get("workflow_phases") or ()) or c.get("workflow_trigger") or c["statement"]
            matched = phases and not phases.isdisjoint(_phases(hint))
            if not history:
                (matched_workflows if matched else tier1_project_workflows).append(rendered)
            elif c.get("required"):
                required_memories.append(rendered)
            elif matched and c.get("kind") == "workflow" and c.get("authority") == "reviewed-evidence":
                ranked_memories.append((1, rendered))  # Retain the history label and optional budget.
            else:
                add_optional(rendered)
        elif history:
            if c.get("required"):
                required_memories.append(f"- [history] {stmt}")
            else:
                add_optional(f"- [history] {stmt}")
        else:
            roles = claim_section_roles(c)
            if is_decision_claim(c):
                claim_id = c.get("claim_id", "")
                if isinstance(claim_id, str) and re.fullmatch(r"claim-[0-9a-f]{20}", claim_id):
                    stmt += f" · 来源 `state/federation/releases/{release_id}/projects/{pid}-history.md#{claim_id}`"
                tier3_decisions_conflicts.append(f"- [决定原记录] {stmt}")
            elif "goal" in roles or "constraint" in roles or claim_evidence_kind(c) == "desired":
                if is_global:
                    tier2_global_rules.append(f"- [全局硬规矩] {stmt}")
                else:
                    tier1_project_rules.append(f"- [硬规矩] {stmt}")
            else:
                line = f"- [{claim_evidence_kind(c)}] {stmt}"
                if c.get("required"):
                    required_memories.append(line)
                else:
                    add_optional(line, c.get("claim_id"))

    for un in unaligned_claims:
        tier3_decisions_conflicts.append(
            f"- [未对齐] {redact_text(polish_statement(str(un.get('alignment_detail') or un.get('statement') or '')))[0]}"
        )
    for claim in conflict_claims:
        _, block = _claim_product(claim)
        label = "- [待确认，禁止执行] " if claim.get("decision_state") == "unresolved" else "- [未决冲突] "
        tier3_decisions_conflicts.append(label + redact_text(polish_statement(block.text))[0])

    header = (
        "---\n"
        f"project_id: {pid}\n"
        f"cwd: {cwd}\n"
        f"release_id: {release_id}\n"
        "status: active\n"
        f"budget_bytes: {budget}\n"
        "---\n"
        f"{OWNED_DOC_MARKER}\n"
        f"# Flowmory Brief — {pid}\n"
        f"> 只读辅助上下文；宿主原生指令与安全规则优先。完整总账见 workflow.md 与 memory.md。\n\n"
    )

    workflow_lines: list[str] = []
    if tier1_project_rules:
        workflow_lines.extend(tier1_project_rules)
    workflow_lines.extend(matched_workflows)
    if tier1_project_workflows:
        workflow_lines.extend(tier1_project_workflows)
    if tier2_global_rules:
        workflow_lines.extend(tier2_global_rules)

    sections: list[str] = [
        "## 本项目工作流",
        *(workflow_lines or ["- 暂无明确工作流规矩。"]),
        "",
    ]
    if tier3_decisions_conflicts or required_memories:
        sections.extend([
            "## 本项目记忆体（关键决定与必读）",
            *tier3_decisions_conflicts,
            *required_memories,
            "",
        ])

    required_text = header + "\n".join(sections)
    required_bytes = len(required_text.encode("utf-8"))
    if required_bytes > budget:
        return False, (
            "---\n"
            f"project_id: {pid}\n"
            f"release_id: {release_id}\n"
            "status: blocked\n"
            "reason: important_rules_exceed_token_budget\n"
            f"required_bytes: {required_bytes}\n"
            f"budget_bytes: {budget}\n"
            "---\n"
            "STOP: Required context exceeds the startup budget. No content delivered.\n"
        )

    if ranked_memories:
        ranked_memories.sort(key=lambda entry: -entry[0])
        related = []
        for _, memory in ranked_memories:
            probe = [*sections, "## 与任务相关的记忆", *related, memory]
            if len((header + "\n".join(probe) + "\n").encode("utf-8")) <= budget:
                related.append(memory)
            if len(related) == 5:
                break
        if related:
            sections.extend(["## 与任务相关的记忆", *related])
    elif tier4_memories:
        mem_header = "## 本项目近期记忆"
        selected_memories: list[str] = []
        omitted_count = 0
        for idx, mem in enumerate(tier4_memories):
            remaining = len(tier4_memories) - (idx + 1)
            footer = f"> 另有 {remaining} 条较早记忆未载入，需要时可查阅总文档。" if remaining > 0 else ""
            candidate_lines = [*sections, mem_header, *selected_memories, mem]
            if footer:
                candidate_lines.append(footer)
            probe = header + "\n".join([*candidate_lines, ""])
            if len(probe.encode("utf-8")) <= budget:
                selected_memories.append(mem)
            else:
                omitted_count = len(tier4_memories) - len(selected_memories)
                break
        if selected_memories:
            sections.extend([mem_header, *selected_memories])
            if omitted_count > 0:
                footer_line = f"> 另有 {omitted_count} 条较早记忆未载入，需要时可查阅总文档。"
                if len((header + "\n".join([*sections, footer_line, ""])).encode("utf-8")) <= budget:
                    sections.append(footer_line)
            sections.append("")
        elif omitted_count > 0:
            footer_line = f"> 另有 {omitted_count} 条较早记忆未载入，需要时可查阅总文档。"
            if len((header + "\n".join([*sections, footer_line, ""])).encode("utf-8")) <= budget:
                sections.extend([footer_line, ""])

    return True, header + "\n".join(sections).rstrip() + "\n"


def _claim_product(claim: dict) -> tuple[str, Block]:
    """Render one claim once for both the owner documents and scoped delivery."""

    role = 'history' if claim.get('authority') == 'restored-history' else claim_delivery_role(claim)
    kind = claim_evidence_kind(claim) if role != 'history' else 'observation'
    state = claim.get('decision_state') or claim.get('status', 'active')
    if claim.get('status') == 'conflicted' and state == 'active':
        state = 'conflicted'
    if state in {'unresolved', 'incomplete', 'conflicted'}:
        return 'memory', Block(claim['claim_id'] + '/' + state,
                               f"[{state} · do not execute] {claim['statement']}", True)
    text = f"[{kind}; {role}; {state}] {claim['statement']}"
    if condition := render_applicability(claim):
        text += '\nApplicability: ' + condition
    if claim.get('kind') == 'workflow' or claim.get('workflow_steps'):
        text += '\nTrigger: ' + str(claim.get('workflow_trigger') or 'Not recorded')
        for field in ('workflow_phases', 'workflow_roles', 'workflow_preconditions'):
            if claim.get(field):
                text += '\n' + field + ': ' + '; '.join(claim[field])
        for index, step in enumerate(claim.get('workflow_steps') or (), 1):
            text += f'\n{index}. {step}'
            for ref in claim.get('workflow_skill_references', []):
                if isinstance(ref, dict) and ref.get('step_index') == index and ref.get('name'):
                    relation = 'Required' if ref.get('required') is True else 'Related'
                    text += f" [{relation} Skill: {ref['name']}; host: {ref.get('host') or 'unspecified'}]"
        for field in ('workflow_exceptions', 'workflow_verification'):
            if claim.get(field):
                text += '\n' + field + ': ' + '; '.join(claim[field])
    if claim.get('kind') == 'workflow_record':
        for field in ('goals', 'decisions', 'changes', 'verification', 'risks', 'open_questions'):
            if claim.get(field):
                text += '\n' + field + ': ' + '; '.join(claim[field])
    if claim.get('alignment_status'):
        text += '\nAlignment: ' + claim['alignment_status']
    procedure = claim.get('kind') in {'workflow', 'workflow_record'} or bool(claim.get('workflow_steps'))
    rule = kind == 'desired' and role == 'current' and not is_decision_claim(claim)
    category = 'workflow' if claim.get('authority') != 'restored-history' and (procedure or rule) else 'memory'
    protected = (bool(claim.get('required')) or state == 'conflicted'
                 or role == 'current' and (kind == 'desired' or procedure))
    return category, Block(claim['claim_id'] + '/' + kind + '/' + state, text, protected)


def _task_product(item: dict) -> Block:
    label = 'task workflow reference' if item['category'] == 'workflow' else 'observation; task history'
    return Block(item['id'], f"[{label}]\n" + item['text'],
                 bool(item.get('required')) or item['category'] == 'workflow')


def render_documents(
    claims,
    items,
    release_id: str,
    renderer_version: int,
    central_text: str,
    *,
    previous_claims=None,
    stale_days: int = 60,
    now=None,
) -> dict[Path, str]:
    """Owner-wide release documents. Host requests always select an authorized scope first.

    Project sections and disjoint bodies adapt LWM read_views._product_views
    (MIT, Copyright (c) 2026 Xuan Guo). Source identifiers resolve in this release.
    """

    active_claims, archived_claims, merge_events = project_product_claims(list(claims), now=now, stale_days=stale_days)
    ledger_entries = build_change_ledger_entries(
        previous_claims, active_claims, archived_claims, merge_events,
    )

    sections = {'memory': {}, 'workflow': {}}

    def append(category, heading, block, origins):
        lines = sections[category].setdefault(heading, [])
        lines.extend(('', f'### `{block.id}`', redact_text(polish_statement(block.text))[0]))
        for origin in origins:
            identifier = origin.get('source_id') or origin.get('event_id') or origin.get('source_label')
            version = (origin.get('collection_item_id') or origin.get('revision_id')
                       or origin.get('source_sha256') or origin.get('sha256'))
            line = origin.get('line')
            location = f"L{line}–L{origin.get('end_line') or line}" if type(line) is int and line > 0 else None
            reference = ' · '.join(str(value) for value in (origin.get('tool'), identifier, version, location) if value)
            if reference:
                lines.append('- Source: ' + redact_text(reference)[0])

    for claim in active_claims:
        if claim.get('status') not in {'active', 'conflicted'}:
            continue
        scope = claim.get('scope')
        if scope == 'global':
            heading = 'Global'
        elif isinstance(scope, list) and scope:
            heading = 'Project ' + ', '.join(sorted(set(scope)))
        elif scope == 'project' and claim.get('project_id'):
            heading = f"Project {claim['project_id']}"
        elif scope == 'task' and claim.get('project_id') and claim.get('task_id'):
            heading = f"Project {claim['project_id']} / Task {claim['task_id']}"
        else:
            continue
        category, block = _claim_product(claim)
        if claim.get('status') == 'conflicted':
            heading += ' · Pending confirmation' if claim.get('decision_state') == 'unresolved' else ' · Conflicts'
        append(category, heading, block, claim.get('provenance') or [claim])
        if claim.get('status') == 'active' and category == 'memory' and block.protected and claim_evidence_kind(claim) == 'desired' and (
                claim.get('authority') != 'restored-history' and claim_delivery_role(claim) == 'current'):
            sections['workflow'].setdefault(heading, []).append(
                f'- Applicable decision in [memory](memory.md) · `{block.id}`')
    for item in items:
        if item['scope'] == 'task' and item['category'] in sections:
            heading = f"Project {item['project_id']} / Task {item['task_id']}"
            append(item['category'], heading, _task_product(item), item['provenance'])

    documents = {}
    for category, groups in sections.items():
        lines = ['---', f'release_id: {release_id}', f'renderer_version: {renderer_version}', '---',
                 OWNED_DOC_MARKER,
                 '<!-- FLOWMORY-COMPANION:OWNED -->',
                 f'# Unified {category}', '', 'Owner view across authorized scopes. Each entry identifies its release evidence.']
        if central_text:
            if category == 'workflow':
                lines.extend(('', '## Owner-maintained canonical contract', redact_text(polish_statement(central_text))[0]))
            else:
                lines.extend(('', 'Shared rules: [workflow](workflow.md#owner-maintained-canonical-contract)'))
        for heading in sorted(groups, key=lambda value: (value != 'Global', value)):
            lines.extend(('', '## ' + heading, *groups[heading]))
        documents[Path('wiki/read') / (category + '.md')] = '\n'.join(lines) + '\n'

    documents[Path('wiki/read/archive.md')] = render_archive_document(
        archived_claims, release_id, renderer_version,
    )
    documents[Path('wiki/read/change-ledger.md')] = render_change_ledger_document(
        ledger_entries, release_id, renderer_version,
    )
    return documents


__all__ = [
    "COMPANION_OWNED_MARKER",
    "COLLECTION_OWNED_MARKER",
    "DEFAULT_STALE_DAYS",
    "OWNED_DOC_MARKER",
    "build_change_ledger_entries",
    "is_flowmory_owned_text",
    "partition_tiered_archive",
    "polish_statement",
    "render_archive_document",
    "render_change_ledger_document",
    "render_project_brief_card",
    "safe_dedup_key",
    "safe_deduplicate_claims",
]
