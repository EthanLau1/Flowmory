"""Read-only user-level views of the current native-memory publication.

Workflow rules and memory are two projections of one validated release.
This view neither promotes candidates nor modifies native/runtime state.
"""

import re
from pathlib import Path
from typing import Any

from flowmory.memory_federation import RELEASE_PATH, load_published_memory
from flowmory.privacy import redact_text
from flowmory.user_scope import ensure_user_scope

PAGE_SIZE = 20
LOOP = re.compile(r"按\s*Loop\s*推进[：:]\s*([^。\n]+)", re.I)


def _item(claim: dict) -> dict:
    return {
        "id": claim.get("claim_id"),
        "text": redact_text(str(claim.get("statement") or ""))[0],
        "tool": claim.get("tool") or "unknown",
        "source": claim.get("source_label") or "",
        "line": claim.get("line"),
        "scope": claim.get("scope") or "unknown",
        "section": claim.get("section") or [],
        "provenance": [
            {key: redact_text(str(p.get(key) or ""))[0] for key in ("tool", "source_label", "event_id", "candidate_id")}
            for p in claim.get("provenance", []) if isinstance(p, dict)
        ],
    }


def unified_status(root: Path, *, offset: int = 0) -> dict[str, Any]:
    owner_id = ensure_user_scope(root)
    if offset < 0:
        raise ValueError("Memory offset must be nonnegative")
    published = load_published_memory(root, limit=None)
    available = bool(published["release_id"])
    if not available and (root / RELEASE_PATH).exists():
        raise ValueError("统一记忆发布不完整或已损坏，请核查当前发布。")
    claims = published["claims"]
    global_claims = [c for c in claims if c.get("scope") == "global"]
    rules = [c for c in global_claims if c.get("source_label") in {"agents", "patterns"}
             or c.get("kind") == "directive"
             or any(re.search(r"workflow|工作流|执行原则", str(s), re.I) for s in c.get("section", []))]
    loops: dict[tuple[str, ...], dict] = {}
    for claim in global_claims:
        match = LOOP.search(redact_text(str(claim.get("statement") or ""))[0])
        if match:
            steps = tuple(s.strip() for s in re.split(r"\s*(?:->|→|⇒)\s*", match[1]) if s.strip())
            if len(steps) >= 2:
                loops.setdefault(steps, claim)
    steps, loop_source = (next(iter(loops.items())) if len(loops) == 1 else ((), None))
    workflows = [
        {
            "id": c["claim_id"], "kind": "workflow", "title": _item(c)["text"],
            "summary": redact_text(str(c.get("context") or ""))[0],
            "steps": [redact_text(str(s))[0] for s in c.get("workflow_steps", [])],
            "trigger": redact_text(str(c.get("workflow_trigger") or ""))[0],
            "exceptions": [redact_text(str(s))[0] for s in c.get("workflow_exceptions", [])],
            "verification": [redact_text(str(s))[0] for s in c.get("workflow_verification", [])],
            "scope": c.get("scope") or "unknown", "sources": [_item(c)], "status": "active",
        }
        for c in claims if c.get("kind") == "workflow"
    ]
    source_tools = {str(c.get("tool")) for c in claims if c.get("tool")}
    records = [{**c, "sources": [_item(c)], "records": [
        {"field": field, "items": [redact_text(str(value))[0] for value in c.get(field, [])]}
        for field in ("goals", "decisions", "changes", "verification", "risks", "open_questions") if c.get(field)]}
        for c in claims if c.get("kind") == "workflow_record"]
    for claim in claims:
        source_tools.update(str(p["tool"]) for p in claim.get("provenance", []) if isinstance(p, dict) and p.get("tool"))
    snapshots = root / "raw/tool-snapshots"
    captured = {p.name for p in snapshots.iterdir() if p.is_dir() and (p / "current").is_dir()} if snapshots.is_dir() else set()
    # Admitted event-only hosts may have no native file snapshot.
    captured.update(source_tools)
    scope_counts = {"global": 0, "project": 0, "unknown": 0}
    for claim in claims:
        scope = claim.get("scope")
        group = "global" if scope == "global" else "project" if isinstance(scope, list) and scope else "unknown"
        scope_counts[group] += 1
    # Keep the integrated body navigable without shipping all private content at once.
    ordered = sorted(claims, key=lambda c: (c.get("scope") != "global", str(c.get("claim_id", ""))))
    offset = min(offset, max(0, ((len(ordered) - 1) // PAGE_SIZE) * PAGE_SIZE))
    return {
        "available": available,
        "owner_id": owner_id,
        "release_id": published["release_id"],
        "generated_at": published.get("generated_at"),
        "coverage": {
            "published_sources": sorted(source_tools),
            "captured_sources": sorted(captured),
            "unmerged_sources": sorted(captured - source_tools),
        },
        "workflow": {
            "id": "workflow", "basis": "fused_evidence" if workflows else "published_rules", "steps": list(steps),
            "workflows": workflows,
            "records": records,
            "loop_source": _item(loop_source) if loop_source else None,
            "ambiguous_loop": len(loops) > 1,
            "rule_count": len(rules), "rules": [_item(c) for c in rules],
        },
        "memory": {
            "id": "memory", "total_count": len(claims) if available else None,
            "scope_counts": scope_counts, "conflict_count": len(published["conflicts"]),
            "offset": offset, "page_size": PAGE_SIZE,
            "items": [_item(c) for c in ordered[offset:offset + PAGE_SIZE]],
        },
    }
