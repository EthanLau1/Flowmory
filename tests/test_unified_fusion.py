"""Synthetic user-owned sources, reviews, publication and withdrawal."""

import json
from dataclasses import replace

import pytest

from flowmory import memory_compiler as compiler
from flowmory.memory_federation import compile_federated_memory, load_published_memory
from flowmory.structured_candidates import (
    build_workflow_candidates, review_candidate, save_candidate,
)


@pytest.fixture(autouse=True)
def isolated_user(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-user")


def snapshot(root, tool, text="- Workflow: always check the synthetic source evidence.\n"):
    path = root / "raw/tool-snapshots" / tool / "current/AGENTS.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def events(root, tool="codex", count=3):
    rows = []
    base = root / "raw/events/processed/2026-01-01"
    base.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        row = {
            "event_id": f"{tool}-event-{i}", "event_type": "verification",
            "tool": tool, "project_id": "synthetic-project", "task": "run validation",
            "verification": ["synthetic source validated"], "changes": ["inspect source"],
            "steps": ["inspect source", "run validation"],
            "timestamp": "2026-01-01T12:00:00+00:00",
        }
        (base / f"{row['event_id']}.json").write_text(json.dumps(row))
        rows.append(row)
    return rows


def accepted_workflow(root, rows):
    candidate = build_workflow_candidates(rows)[0]
    save_candidate(root, candidate)
    review_candidate(root, candidate.candidate_id, decision="accept")
    return candidate


def published(root):
    compile_federated_memory(root)
    return load_published_memory(root, limit=None)


def test_all_captured_registered_sources_fuse_and_keep_provenance(tmp_path):
    for tool in ("codex", "opencode", "claude-code", "cursor"):
        snapshot(tmp_path, tool)
    snapshot(tmp_path, "unconfigured-host")
    data = published(tmp_path)
    assert len(data["claims"]) == 1
    assert {p["tool"] for p in data["claims"][0]["provenance"]} == {
        "codex", "opencode", "claude-code", "cursor",
    }
    assert data["owner_id"] == "synthetic-user"


def test_rule_text_formats_supported_without_reading_configuration_json(tmp_path):
    current = tmp_path / "raw/tool-snapshots/cursor/current"
    current.mkdir(parents=True)
    for name in ("rules.mdc", "rules.txt", "AGENTS", ".traerules", "traerules"):
        (current / name).write_text("scope: global\n- Workflow: always validate synthetic evidence.\n")
    (current / "settings.json").write_text('{"rule":"Never publish this configuration"}')
    (current / "host.py").write_text("Never publish this executable source")
    data = published(tmp_path)
    assert len(data["claims"]) == 1
    assert len(data["claims"][0]["provenance"]) == 5
    assert not any("configuration" in c["statement"] for c in data["claims"])


def test_distinct_admitted_verifications_are_not_spurious_conflicts(tmp_path):
    rows = events(tmp_path, count=2)
    rows[1]["verification"] = ["a different synthetic source validated"]
    (tmp_path / "raw/events/processed/2026-01-01/codex-event-1.json").write_text(json.dumps(rows[1]))
    data = published(tmp_path)
    assert len([c for c in data["claims"] if c["kind"] == "project-memory"]) == 2
    assert len([c for c in data["claims"] if c["kind"] == "workflow_record"]) == 2
    assert data["conflicts"] == []


def test_reviewed_workflows_fuse_across_tools_with_one_scope_and_sources(tmp_path):
    accepted_workflow(tmp_path, events(tmp_path, "codex"))
    accepted_workflow(tmp_path, events(tmp_path, "cursor"))
    workflows = [c for c in published(tmp_path)["claims"] if c["kind"] == "workflow"]
    assert len(workflows) == 1
    assert workflows[0]["workflow_steps"]
    assert workflows[0]["workflow_verification"] == ["synthetic source validated"]
    assert workflows[0]["scope"] == ["synthetic-project"]
    assert {p["tool"] for p in workflows[0]["provenance"]} == {"codex", "cursor"}


def test_merged_loser_source_withdrawal_blocks_old_projection_before_republication(tmp_path):
    for tool in ("codex", "cursor"):
        accepted_workflow(tmp_path, events(tmp_path, tool))
    workflow = next(c for c in published(tmp_path)["claims"] if c["kind"] == "workflow")
    assert len(workflow["publication_inputs"]) == 2
    contributor = next(p for p in workflow["provenance"] if p["tool"] != workflow["tool"])
    (tmp_path / "raw/events/processed/2026-01-01" / f"{contributor['event_id']}.json").unlink()
    # The winning candidate remains valid, but the published combined proof
    # includes a now-invalid contribution. Do not serve that old union.
    assert not any(c["kind"] == "workflow" for c in load_published_memory(tmp_path)["claims"])
    remaining = next(c for c in published(tmp_path)["claims"] if c["kind"] == "workflow")
    assert {p["tool"] for p in remaining["provenance"]} == {workflow["tool"]}
    assert len(remaining["publication_inputs"]) == 1


def test_changed_steps_remain_conflicted_instead_of_arbitrary_selection(tmp_path):
    accepted_workflow(tmp_path, events(tmp_path, "codex"))
    rows = events(tmp_path, "cursor")
    for row in rows:
        row["changes"] = ["different approved step"]
        row["steps"] = ["different approved step"]
        (tmp_path / "raw/events/processed/2026-01-01" / f"{row['event_id']}.json").write_text(json.dumps(row))
    accepted_workflow(tmp_path, rows)
    data = published(tmp_path)
    assert not [c for c in data["claims"] if c["kind"] == "workflow"]
    assert len([c for c in data["conflicts"] if c["kind"] == "workflow"]) == 2


def test_admitted_project_memory_and_valid_accepted_analysis_share_release(tmp_path):
    rows = events(tmp_path, count=1)
    accepted = compiler.Candidate(
        candidate_id="accepted-summary", kind="summary", claim="Synthetic validation retained",
        scope=("synthetic-project",), evidence_ids=(rows[0]["event_id"],), state="accepted",
    )
    compiler.save_candidate(tmp_path, accepted)
    compiler.save_candidate(tmp_path, replace(accepted, candidate_id="unapproved", state="analyzed"))
    compiler.save_candidate(tmp_path, replace(accepted, candidate_id="forged", evidence_ids=("absent",)))
    compiler.save_candidate(tmp_path, replace(accepted, candidate_id="wrong-scope", scope=("foreign",)))
    data = published(tmp_path)
    assert {c["kind"] for c in data["claims"]} == {"project-memory", "workflow_record", "summary"}
    assert {c["candidate_id"] for c in data["claims"] if c["candidate_id"]} == {"accepted-summary"}
    assert all(c["scope"] == ["synthetic-project"] for c in data["claims"])


def test_accepted_flag_does_not_override_operational_or_withdrawn_evidence(tmp_path):
    rows = events(tmp_path)
    accepted_workflow(tmp_path, rows)
    data = published(tmp_path)
    assert any(c["kind"] == "workflow" for c in data["claims"])
    path = tmp_path / "raw/events/processed/2026-01-01/codex-event-0.json"
    row = rows[0] | {"status": "withdrawn"}
    path.write_text(json.dumps(row))
    # No runner cycle is required to stop serving withdrawn evidence.
    assert not any(c["kind"] == "workflow" for c in load_published_memory(tmp_path)["claims"])
    assert not any(c["kind"] == "workflow" for c in published(tmp_path)["claims"])


def test_analysis_evidence_hash_rejects_changed_inputs(tmp_path):
    rows = events(tmp_path, count=1)
    candidate = compiler.Candidate(
        candidate_id="reviewed", kind="summary", claim="Synthetic validation retained",
        scope=("synthetic-project",), evidence_ids=(rows[0]["event_id"],), state="accepted",
        analysis_evidence_hash=compiler._hash_evidence(compiler.sanitize_evidence(rows)),
    )
    compiler.save_candidate(tmp_path, candidate)
    assert any(c["candidate_id"] == "reviewed" for c in published(tmp_path)["claims"])
    rows[0]["verification"] = ["changed validation result"]
    (tmp_path / "raw/events/processed/2026-01-01/codex-event-0.json").write_text(json.dumps(rows[0]))
    assert not any(c["candidate_id"] == "reviewed" for c in published(tmp_path)["claims"])


def test_unchanged_publication_retains_release_and_retraction_stays_stable(tmp_path):
    rows = events(tmp_path)
    candidate = accepted_workflow(tmp_path, rows)
    first = compile_federated_memory(tmp_path)
    second = compile_federated_memory(tmp_path)
    assert first["release_id"] == second["release_id"]
    assert second["unchanged"] is True
    review_candidate(tmp_path, candidate.candidate_id, decision="reject")
    third = compile_federated_memory(tmp_path)
    assert third["release_id"] != first["release_id"]
    assert compile_federated_memory(tmp_path)["release_id"] == third["release_id"]


def test_other_user_event_rejected_even_inside_owned_root(tmp_path):
    rows = events(tmp_path, count=1)
    rows[0]["owner_id"] = "other-synthetic-user"
    (tmp_path / "raw/events/processed/2026-01-01/codex-event-0.json").write_text(json.dumps(rows[0]))
    assert published(tmp_path)["claims"] == []
    with pytest.raises(ValueError, match="different user"):
        compile_federated_memory(tmp_path, owner_id="other-synthetic-user")
