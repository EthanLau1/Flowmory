"""Exercise publication, API and native recall using only invented host data."""

import json
import os
from pathlib import Path
import subprocess
import sys

from flowmory import context, gateway
from flowmory.memory_federation import compile_federated_memory
from flowmory.structured_candidates import build_workflow_candidates, review_candidate, save_candidate


def test_three_hosts_share_one_reviewed_workflow_memory_and_version(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "example-user-a")
    tools = ["codex", "opencode", "claude-code"]
    events = []
    directory = tmp_path / "raw/events/processed/example"
    directory.mkdir(parents=True)
    for tool in tools:
        snapshot = tmp_path / "raw/tool-snapshots" / tool / "current/agents.md"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text("# User preferences\n- Always verify example changes.\n")
        for index in range(3):
            event = {"event_id": f"example-{tool}-{index}", "event_type": "verification",
                     "tool": tool, "project_id": f"example-project-{index % 2}",
                     "task": "Run example verification", "changes": ["Inspect example source"],
                     "steps": ["Inspect example source"],
                     "verification": ["Example checks passed"], "tags": ["example-verification"]}
            events.append(event)
            (directory / f"{event['event_id']}.json").write_text(json.dumps(event))
    candidates = build_workflow_candidates(events)
    assert len(candidates) == 3
    for candidate in candidates:
        save_candidate(tmp_path, candidate)
    project_path = str(tmp_path / "example-project")
    (tmp_path / "state/project-map.json").write_text(json.dumps({project_path: "example-project-0"}))
    compile_federated_memory(tmp_path)
    pending = gateway.handle_api(tmp_path, "GET", "/api/unified/status")
    assert pending["workflow"]["workflows"] == []
    for candidate in candidates:
        review_candidate(tmp_path, candidate.candidate_id, decision="accept")
    publication = compile_federated_memory(tmp_path)
    snapshot = gateway.handle_api(tmp_path, "GET", "/api/unified/status")
    assert snapshot["release_id"] == publication["release_id"] != pending["release_id"]
    assert snapshot["workflow"]["id"] == "workflow"
    assert snapshot["memory"]["id"] == "memory"
    assert snapshot["coverage"]["published_sources"] == sorted(tools)
    assert snapshot["coverage"]["unmerged_sources"] == []
    assert set(snapshot["coverage"]["published_sources"]).issubset(snapshot["coverage"]["captured_sources"])
    assert len(snapshot["workflow"]["workflows"]) == 1
    plan = snapshot["workflow"]["workflows"][0]
    assert "Inspect example source" in plan["steps"]
    assert plan["verification"] == ["Example checks passed"]
    assert {p["tool"] for source in plan["sources"] for p in source["provenance"]} == set(tools)
    assert compile_federated_memory(tmp_path)["release_id"] == publication["release_id"]
    for tool in tools:
        recalled = context.build(tmp_path, tool=tool, project_path=None, limit=50)
        assert recalled.data["unified_memory"]["release_id"] == publication["release_id"]
        # Scoped workflow is recalled for the matching project rather than
        # converted into an unconditional global rule.
        workflow_claims = [c for c in recalled.data["unified_memory"]["claims"] if c.get("kind") == "workflow"]
        assert workflow_claims == []
        project_recall = context.build(tmp_path, tool=tool, project_path=project_path, limit=50)
        assert project_recall.data["unified_memory"]["release_id"] == publication["release_id"]
        assert "step: Inspect example source" in project_recall.markdown
        result = subprocess.run(
            [sys.executable, "-m", "flowmory", "hub", "context", str(tmp_path), "--tool", tool,
             "--project", project_path, "--format", "json", "--limit", "20"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "HOME": str(tmp_path / "example-home"), "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, check=True,
        )
        assert json.loads(result.stdout)["unified_memory"]["release_id"] == publication["release_id"]
    # Removing a reviewed source invalidates its plan contribution.
    (directory / "example-claude-code-0.json").unlink()
    changed = compile_federated_memory(tmp_path)
    assert changed["release_id"] != publication["release_id"]
    plan = gateway.handle_api(tmp_path, "GET", "/api/unified/status")["workflow"]["workflows"][0]
    assert {p["tool"] for source in plan["sources"] for p in source["provenance"]} == {"codex", "opencode"}
