"""Read-only user-level views of the current native-memory publication.

Workflow rules and memory are two projections of one validated release.
This view neither promotes candidates nor modifies native/runtime state.
"""

import hashlib
import re
from pathlib import Path
from typing import Any

from flowmory.memory_federation import RELEASE_PATH, load_published_memory
from flowmory.privacy import redact_text, redact_value as _redact_value
from flowmory.user_scope import ensure_user_scope
from flowmory.federation_resolve import claim_delivery_role, claim_evidence_kind, render_applicability

PAGE_SIZE = 20
LOOP = re.compile(r"按\s*Loop\s*推进[：:]\s*([^。\n]+)", re.I)


def _safe_identifier(value: Any) -> Any:
    """Keep ordinary lookup IDs stable; sensitive display IDs stay distinct."""
    if not isinstance(value, str) or not redact_text(value)[1]:
        return value
    return "safe-id-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _item(claim: dict) -> dict:
    return {
        "id": _safe_identifier(claim.get("claim_id")),
        "text": redact_text(str(claim.get("statement") or "") +
                            ("\nApplicability: " + render_applicability(claim) if render_applicability(claim) else ""))[0],
        "tool": _safe_identifier(str(claim.get("tool") or "unknown")),
        "source": redact_text(str(claim.get("source_label") or ""))[0],
        "line": _redact_value(claim.get("line")),
        "scope": _redact_value(claim.get("scope") or "unknown"),
        "section": _redact_value(claim.get("section") or []),
        "authority": _safe_identifier(claim.get("authority")),
        "delivery_role": "history" if claim.get("authority") == "restored-history" else claim_delivery_role(claim),
        "evidence_kind": claim_evidence_kind(claim),
        "source_role": claim.get("source_role"),
        "restored_from": _redact_value(claim.get("restored_from")),
        "provenance": [
            {key: (_safe_identifier(str(p.get(key) or "")) if key in {"tool", "event_id", "candidate_id"}
                   else redact_text(str(p.get(key) or ""))[0])
             for key in ("tool", "source_label", "event_id", "candidate_id")}
            for p in claim.get("provenance", []) if isinstance(p, dict)
        ],
    }


def _workflow_reports(claims: list[dict]) -> dict:
    """Summarize live, version-bound reports without certifying or changing rules."""
    from flowmory.project_memory import timestamp_key

    grouped = {}
    for record in claims:
        if record.get("kind") != "workflow_record" or record.get("authority") == "restored-history":
            continue
        for row in record.get("source_records", []):
            target = row.get("workflow_claim_id")
            if target and row.get("verification_status") in ("passed", "failed"):
                grouped.setdefault((record["project_id"], target), {})[row["event_id"]] = row
    summaries = {}
    for key, events in grouped.items():
        failures = sorted(_safe_identifier(eid) for eid, row in events.items()
                          if row["verification_status"] == "failed")
        latest = max(timestamp_key(row["timestamp"]) for row in events.values())
        summaries[key] = dict(passed=len(events) - len(failures), failed=len(failures),
                              latest=latest.isoformat() if latest.year > 1 else None, failures=failures)
    return summaries


def unified_status(root: Path, *, offset: int = 0, authenticated: bool = True) -> dict[str, Any]:
    owner_id = ensure_user_scope(root)
    if offset < 0:
        raise ValueError("Memory offset must be nonnegative")
    from flowmory import collection, native_consumption
    from flowmory.tool_registry import ToolRegistry
    native = native_consumption.overview(definition.tool_id for definition in ToolRegistry.load(root).all())
    try:
        collected = collection.status(root, authenticated=authenticated)
    except (OSError, ValueError, KeyError, TypeError):
        collected = {"status": "error", "available": False, "reason": "collection_unavailable"}
    published = load_published_memory(root, limit=None)
    if published.get("status") == "paused":
        return {
            "collection": collected,
            "native_consumption": native,
            "status": "paused",
            "reason": published.get("reason", "publication_paused"),
            "available": False,
            "owner_id": owner_id,
            "release_id": _safe_identifier(published.get("release_id")),
            "generated_at": published.get("generated_at"),
            "coverage": {
                "published_sources": [],
                "captured_sources": [],
                "unmerged_sources": [],
            },
            "workflow": {
                "id": "workflow", "basis": "paused", "steps": [], "workflows": [], "records": [],
                "loop_source": None, "ambiguous_loop": False, "rule_count": 0, "rules": [],
                "skills": {"items": [], "total": 0, "mode": "step_bound_only"},
            },
            "memory": {
                "id": "memory", "total_count": 0, "scope_counts": {"global": 0, "project": 0, "unknown": 0},
                "conflict_count": 0, "page_total": None, "offset": 0, "page_size": PAGE_SIZE, "items": [],
            },
            "skills": {"items": [], "total": 0, "mode": "step_bound_only"},
        }
    available = bool(published["release_id"])
    if not available and (root / RELEASE_PATH).exists():
        raise ValueError("统一记忆发布不完整或已损坏，请核查当前发布。")
    claims = [c for c in published["claims"] if c.get("scope") != "task"]
    pending = [c for c in published['conflicts'] if authenticated and c.get('scope') != 'task']
    global_claims = [c for c in claims if c.get("scope") == "global"
                     and c.get("authority") != "restored-history"]
    rules = [c for c in global_claims if claim_evidence_kind(c) == "desired"
             and claim_delivery_role(c) == "current"]
    loops: dict[tuple[str, ...], dict] = {}
    for claim in global_claims:
        if claim not in rules:
            continue
        match = LOOP.search(redact_text(str(claim.get("statement") or ""))[0])
        if match:
            steps = tuple(s.strip() for s in re.split(r"\s*(?:->|→|⇒)\s*", match[1]) if s.strip())
            if len(steps) >= 2:
                loops.setdefault(steps, claim)
    steps, loop_source = (next(iter(loops.items())) if len(loops) == 1 else ((), None))

    def _item_view(claim: dict) -> dict:
        item = _item(claim)
        if claim.get('status') == 'conflicted':
            item.update(text='[待确认 · Do not execute] ' + item['text'],
                        delivery_role='history', evidence_kind='observation')
        if not authenticated:
            item.update(text="", source="", section=[], provenance=[])
        return item

    reports = _workflow_reports(claims) if authenticated else {}
    workflows = [
        {
            "id": _safe_identifier(c["claim_id"]), "kind": "workflow",
            "title": "" if not authenticated else _item(c)["text"],
            "summary": "" if not authenticated else redact_text(str(c.get("context") or ""))[0],
            "steps": [] if not authenticated else [redact_text(str(s))[0] for s in c.get("workflow_steps", [])],
            "trigger": "" if not authenticated else redact_text(str(c.get("workflow_trigger") or ""))[0],
            **{key: _redact_value(c.get("workflow_" + key) or []) if authenticated else []
               for key in ("phases", "roles", "preconditions")},
            "exceptions": [] if not authenticated else [redact_text(str(s))[0] for s in c.get("workflow_exceptions", [])],
            "verification": [] if not authenticated else [redact_text(str(s))[0] for s in c.get("workflow_verification", [])],
            "scope": _redact_value(c.get("scope") or "unknown"), "sources": [_item_view(c)], "status": "active",
            "skill_references": [] if not authenticated else ([redact_text(str(s))[0] for s in c.get("skill_references", [])] if c.get("skill_references") else []),
            "alignment_status": c.get("alignment_status", "unverified"),
            "reports": reports.get((c["scope"][0], c["claim_id"]))
                       if isinstance(c.get("scope"), list) and len(c["scope"]) == 1 else None,
            "workflow_skill_references": [] if not authenticated else _redact_value(c.get("workflow_skill_references") or []),
            "delivery_role": claim_delivery_role(c),
            "evidence_kind": claim_evidence_kind(c),
            "source_role": c.get("source_role"),
        }
        for c in claims if c.get("kind") == "workflow" and c.get("authority") != "restored-history"
    ]
    source_tools = {_safe_identifier(str(c.get("tool"))) for c in claims if c.get("tool")}
    records = [{**_redact_value(c), "claim_id": _safe_identifier(c.get("claim_id")),
                "id": _safe_identifier(c.get("id")),
                "tool": _safe_identifier(str(c.get("tool") or "unknown")),
                "statement": _redact_value(c.get("statement") or ""),
                "sources": [_item_view(c)], "records": [
        {"field": field, "items": [redact_text(str(value))[0] for value in c.get(field, [])]}
        for field in ("goals", "decisions", "changes", "verification", "risks", "open_questions") if c.get(field)]}
        for c in claims if authenticated and c.get("kind") == "workflow_record"]
    for claim in claims:
        source_tools.update(_safe_identifier(str(p["tool"])) for p in claim.get("provenance", []) if isinstance(p, dict) and p.get("tool"))
    snapshots = root / "raw/tool-snapshots"
    captured = {_safe_identifier(p.name) for p in snapshots.iterdir() if p.is_dir() and (p / "current").is_dir()} if snapshots.is_dir() else set()
    # Admitted event-only hosts may have no native file snapshot.
    captured.update(source_tools)
    # Pending items stay readable in the page but are not counted as admitted
    # memory; the conflict count reports them separately.
    scope_counts = {"global": 0, "project": 0, "unknown": 0}
    for claim in claims:
        scope = claim.get("scope")
        group = "global" if scope == "global" else "project" if scope == "project" or (isinstance(scope, list) and scope) else "unknown"
        scope_counts[group] += 1
    # Keep the integrated body navigable without shipping all private content at once.
    ordered = sorted([*claims, *pending], key=lambda c: (c.get("scope") != "global", str(c.get("claim_id", ""))))
    offset = min(offset, max(0, ((len(ordered) - 1) // PAGE_SIZE) * PAGE_SIZE))
    return {
        "collection": collected,
        "native_consumption": native,
        "available": available,
        "owner_id": owner_id,
        "release_id": _safe_identifier(published["release_id"]),
        "generated_at": published.get("generated_at"),
        "coverage": {
            "published_sources": sorted(source_tools),
            "captured_sources": sorted(captured),
            "unmerged_sources": sorted(captured - source_tools),
        },
        "workflow": {
            "id": "workflow", "basis": "fused_evidence" if workflows else "published_rules",
            "steps": list(steps) if authenticated else [],
            "workflows": workflows,
            "records": records,
            "loop_source": _item_view(loop_source) if loop_source else None,
            "ambiguous_loop": len(loops) > 1,
            "rule_count": len(rules), "rules": [_item_view(c) for c in rules],
            "skills": {"items": [], "total": 0, "mode": "step_bound_only"},
        },
        "memory": {
            "id": "memory", "total_count": len(claims) if available else None,
            "scope_counts": scope_counts, "conflict_count": len(pending),
            "page_total": len(ordered) if available else None,
            "offset": offset, "page_size": PAGE_SIZE,
            "items": [_item_view(c) for c in ordered[offset:offset + PAGE_SIZE]],
        },
        "skills": {"items": [], "total": 0, "mode": "step_bound_only"},
    }
