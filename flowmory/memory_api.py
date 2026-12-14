"""Small deterministic Retain/Recall/Reflect API for tools and HTTP."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowmory import hub_service
from flowmory.recall import published_recall_packet
from flowmory.runtime_lock import guard, runtime_locked


@runtime_locked
def retain(
    root: Path,
    *,
    tool: str,
    project_path: str,
    task: str,
    event_type: str = "workflow_observation",
    decisions: list[str] | None = None,
    changes: list[str] | None = None,
    verification: list[str] | None = None,
    open_questions: list[str] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    result = hub_service.retain_event(
        root,
        {
            "tool": tool,
            "project_path": project_path,
            "event_type": event_type,
            "task": task,
            "decisions": decisions,
            "changes": changes,
            "verification": verification,
            "open_questions": open_questions,
            "session_id": session_id,
            "source": {"kind": "retain"},
        },
    )
    return {
        "event": result["event"],
        "path": result["absolute_path"],
        "project_id": result["event"]["project_id"],
        "duplicate": result["duplicate"],
        "existing_event_id": result.get("existing_event_id"),
        "receipt": result.get("receipt"),
        "warnings": result.get("warnings", []),
    }


def recall(
    root: Path,
    question: str,
    *,
    project_path: str | None = None,
    limit: int = 6,
    mode: str = "compact",
    native_trace: dict[str, str] | None = None,
    scope: str | None = None,
    release_id: str | None = None,
) -> dict[str, Any]:
    from flowmory.harvest import canonical_data_root
    from flowmory.unified_products import PublicationUnavailable, scoped_publication

    if mode not in {"compact", "deep"}:
        raise ValueError("mode must be compact or deep")
    if scope is None:
        scope = 'project' if project_path else 'global-only'
    if scope not in {'project', 'owner', 'global-only'} or (scope == 'project') != bool(project_path):
        raise ValueError("Recall scope and project path must agree")
    if release_id is not None and (not isinstance(release_id, str) or not release_id or len(release_id) > 128):
        raise ValueError("Invalid expected release_id")
    root = canonical_data_root(root)
    with guard(root, read_only=native_trace is None):
        problem = None
        snapshot = None
        try:
            snapshot = scoped_publication(root, project_path=project_path, owner=scope == 'owner',
                                          release_id=release_id)
        except PublicationUnavailable as exc:
            problem = exc
        except (OSError, ValueError, KeyError, TypeError):
            problem = PublicationUnavailable('unavailable', 'publication_invalid')
        if native_trace is not None:
            if not isinstance(native_trace, dict) or set(native_trace) != {"restore_job_id", "session_id"}:
                raise ValueError("native_trace requires restore_job_id and session_id")
            if scope != 'project':
                raise ValueError("Native recall trace requires an approved project")
            if snapshot is not None:
                from flowmory import native_restore_trace

                return native_restore_trace.recall_with_native_trace(root, question, project_path=project_path,
                                                                    limit=limit, mode=mode, **native_trace)
        packet = published_recall_packet(snapshot, question, project_path=project_path, scope=scope,
                                         limit=limit, mode=mode, warnings=[problem.reason] if problem else [])
        hits = [
            {
                "path": item.source_paths[0] if item.source_paths else "",
                "score": round(item.confidence * 100),
                "excerpt": item.statement,
                "fact_id": item.fact_id,
                "project_id": item.project_id or None,
                "state": item.state,
                "task_id": item.task_id,
                "session_id": item.session_id,
            }
            for item in packet.evidence
        ]
        return {
            "status": problem.status if problem else "ok",
            **({"reason": problem.reason} if problem else {}),
            "release_id": problem.release_id if problem else snapshot.release_id,
            "question": question,
            "project_path": project_path,
            "mode": mode,
            "project_id": packet.project_id,
            "scope": packet.scope,
            "coverage": packet.coverage,
            "packet": packet.as_dict(),
            "hits": hits,
            "notes": [
                f"Coverage: {packet.coverage}",
                *packet.warnings,
                *(f"Missing: {missing}" for missing in packet.missing),
            ],
        }


@runtime_locked
def reflect_project(root: Path, project_id: str) -> Path:
    """Write a compact state page with source and generation provenance."""

    events: list[dict[str, Any]] = []
    processed = root / "raw" / "events" / "processed"
    if processed.is_dir():
        for path in processed.rglob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and str(payload.get("project_id")) == project_id:
                events.append(payload)
    events.sort(key=lambda row: str(row.get("timestamp") or ""), reverse=True)
    target = root / "wiki" / "projects" / project_id / "STATE.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"title: Project State {project_id}",
        "type: project-state",
        f"project_id: {project_id}",
        f"updated: {datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')}",
        "sources: [raw/events/processed]",
        "---",
        "",
        f"# Project State: {project_id}",
        "",
        "## Recent Verified Work",
    ]
    for event in events[:12]:
        task = str(event.get("task") or event.get("event_type") or "(untitled)").replace("\n", " ")
        verification = "; ".join(str(item) for item in event.get("verification") or [])
        suffix = f" | verified: {verification}" if verification else ""
        lines.append(f"- {event.get('timestamp', 'unknown')} | {event.get('tool', 'unknown')} | {task}{suffix}")
    if not events:
        lines.append("- (no processed events)")
    lines.extend(["", "## Provenance", "- Generated by `flowmory reflect` from processed event evidence.", ""])
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


__all__ = ["recall", "reflect_project", "retain"]
