"""Small operator controls for an isolated, source-backed workflow demo.

These controls consume events already captured by real hosts. They never run
host collectors, import personal snapshots, or claim a preview was delivered.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from flowmory import context, ingest, memory_compiler, structured_candidates
from flowmory.memory_federation import RELEASE_PATH, compile_federated_memory
from flowmory.project_id import resolve_project_id, resolve_project_root
from flowmory.project_memory import load_processed_events
from flowmory.tool_registry import ToolRegistry
from flowmory.user_scope import ensure_user_scope

CONFIG = Path("state/demo-config.json")
MAX_EVENTS = 100


def _json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected an object: {path.name}")
    return value


def _project(root: Path, config: dict[str, Any]) -> dict[str, str] | None:
    if not config.get("project_path"):
        return None
    from flowmory import project_id

    path = resolve_project_root(config["project_path"])
    identity = project_id.approved_project_for_path(root, path) or resolve_project_id(path).project_id
    return {"id": identity, "name": path.name, "path": str(path)}


def runtime_status(root: Path) -> dict[str, Any]:
    """Read identity and capabilities without creating state or host receipts."""
    root = root.resolve()
    config = _json(root / CONFIG)
    project = _project(root, config)
    demo = config.get("demo") is True
    data_root_id = hashlib.sha256(str(root).encode()).hexdigest()[:20]
    native = _json(root / "state/demo-native-status.json")
    if demo:
        from flowmory.app_review import valid_evidence, valid_record
        for record in native.values():
            if isinstance(record, dict) and record.get("review_method"):
                if not valid_record(root, record):
                    historical = valid_evidence(root, record)
                    record.update(historical_task_completed=historical and record.get("task_completed") is True,
                                  historical_test_exit_code=record.get("controller_test_exit_code") if historical else None,
                                  evidence_status="stale" if historical else "invalid")
                    record.update(task_completed=False, app_context_verified=False,
                                  app_result_verified=False, controller_test_exit_code=None, test_exit_code=None)
                else:
                    record["evidence_status"] = "current"
    if demo:
        from flowmory.local_tools import _demo_delivery

        tools = [{"tool_id": "codex"}, {"tool_id": "claude-code"}]
        _demo_delivery(root, tools)
        for tool in tools:
            for key in {tool["tool_id"], tool["tool_id"].replace("-", "_")}:
                record = native.get(key)
                if isinstance(record, dict):
                    native[key] = {**record, "historical_readback_verified": record.get("readback_verified") is True,
                                   "readback_verified": tool.get("readback_verified") is True}
    return {
        "instance_id": str(config.get("instance_id") or data_root_id),
        "owner_id": ensure_user_scope(root), "data_root_id": data_root_id,
        "project": project, "demo": demo,
        "capabilities": {name: bool(demo and project) for name in
                         ("collect", "review", "publish", "context_preview")},
        "native_status": native,
    }


def _demo(root: Path) -> tuple[Path, dict[str, str]]:
    root = root.resolve()
    status = runtime_status(root)
    project = status["project"]
    if not status["demo"] or not project or not Path(project["path"]).is_dir():
        raise ValueError("This action requires a configured isolated demo project")
    for name in ("state", "raw", "projects", "wiki"):
        if not (root / name).resolve().is_relative_to(root):
            raise ValueError("Demo state must stay inside its isolated data root")
    # Publication reads snapshots too. An isolated demo must not import any
    # captured native personal files through that separate input path.
    if any((root / "raw/tool-snapshots").rglob("*.md")):
        raise ValueError("Demo controls cannot import native memory snapshots")
    files = [p for bucket in ("inbox", "processed")
             for p in (root / "raw/events" / bucket).rglob("*.json")]
    if len(files) > MAX_EVENTS:
        raise ValueError(f"Demo is limited to {MAX_EVENTS} events")
    owner_id = status["owner_id"]
    from flowmory.local_tools import restored_event_authorized

    for path in files:
        if not path.resolve().is_relative_to(root):
            raise ValueError("Demo event must stay inside its isolated data root")
        event = _json(path)
        same_project = False
        try:
            same_project = (
                bool(event.get("project_path"))
                and str(resolve_project_root(event["project_path"])) == project["path"]
                and event.get("project_id") == project["id"]
            )
        except (OSError, TypeError, ValueError):
            pass
        owner_matches = all(event.get(key) in (None, owner_id) for key in ("owner_id", "user_id"))
        if not (same_project and owner_matches) and not restored_event_authorized(root, project, path):
            raise ValueError("Demo event belongs to an unauthorized project")
    return root, project


def workflow_collect(root: Path) -> dict[str, Any]:
    """Ingest already captured demo events and derive pending candidates only."""
    root, _ = _demo(root)
    report = ingest.run(root, auto_promote=False)
    events = [event for _, event in load_processed_events(root)]
    generated = structured_candidates.generate_candidates(root, events)
    return {
        "status": "failed" if report.failed else "busy" if report.skipped else "collected",
        "processed": list(report.processed), "rejected": list(report.rejected),
        "failed": list(report.failed), "candidate_count": len(generated),
        "release_id": _json(root / RELEASE_PATH).get("release_id"),
        "published": False,
    }


def candidates(root: Path) -> dict[str, Any]:
    root = root.resolve()
    ensure_user_scope(root)
    events = {str(e["event_id"]): e for _, e in load_processed_events(root) if e.get("event_id")}
    rows: dict[str, dict[str, Any]] = {}
    for queue, directory in (("structured", structured_candidates.CANDIDATES_DIR),
                             ("analysis", memory_compiler.ANALYSIS_DIR)):
        for path in sorted((root / directory).glob("*.json")):
            item = _json(path)
            candidate_id = str(item.get("candidate_id") or path.stem)
            state = item.get("state", "pending_review" if queue == "structured" else "pending_analysis")
            evidence = item.get("evidence_ids") or []
            row = {
                "id": candidate_id, "kind": item.get("kind"), "state": state,
                "statement": item.get("claim") or item.get("outcome") or item.get("relationship") or "",
                "evidence_ids": evidence,
                "project_ids": sorted({str(events[eid]["project_id"]) for eid in evidence
                                       if eid in events and events[eid].get("project_id")}),
                "can_review": state in ({"pending_review", "corrected"} if queue == "structured" else {"analyzed"}),
                "queue": queue,
            }
            # A pending optional compiler job must not hide a reviewable
            # deterministic candidate with the same identity.
            if candidate_id not in rows or row["can_review"] and queue == "analysis":
                rows[candidate_id] = row
    return {"items": list(rows.values())}


def workflow_review(root: Path, candidate_id: str, decision: str) -> dict[str, Any]:
    root, _ = _demo(root)
    if decision not in {"accept", "reject"}:
        raise ValueError("decision must be accept or reject")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate_id):
        raise ValueError("Invalid candidate id")
    row = next((item for item in candidates(root)["items"] if item["id"] == candidate_id), None)
    if row is None:
        raise FileNotFoundError(candidate_id)
    if not row["can_review"]:
        raise ValueError("Candidate is not awaiting human review")
    if row["queue"] == "structured":
        result = structured_candidates.review_candidate(root, candidate_id, decision=decision)
    else:
        result = memory_compiler.review_analysis_candidate(root, candidate_id, decision=decision).to_dict()
    return {"status": result["state"], "candidate": result, "published": False}


def publish(root: Path) -> dict[str, Any]:
    root, _ = _demo(root)
    return compile_federated_memory(root)


def context_preview(root: Path, tool_id: str) -> dict[str, Any]:
    root, project = _demo(root)
    if ToolRegistry.load(root).resolve(tool_id) is None:
        raise ValueError("Unknown tool id")
    report = context.build(root, tool=tool_id, project_path=project["path"], limit=20)
    from flowmory.context_delivery import build
    delivery = build(root, tool=tool_id, project_path=project['path'], layer='project').data['delivery']
    return {"status": 'blocked' if delivery['status'] == 'blocked' else "prepared", "tool_id": tool_id, "project_id": report.project_id,
            "release_id": delivery.get("release_id"), "updates": delivery.get("updates", []),
            "markdown": delivery['markdown'], 'delivery': delivery, "host_read_verified": False}
