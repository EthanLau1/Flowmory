"""Isolated synthetic service tests; these do not attest native host delivery."""

import json
import shutil

import pytest

from flowmory import demo_workflow, inbox, memory_compiler
from flowmory.events import make_event
from flowmory.memory_federation import load_published_memory
from flowmory.project_id import resolve_project_id
from flowmory.unified_view import unified_status


@pytest.fixture
def demo(tmp_path):
    root = tmp_path / "isolated-demo"
    project = root / "demo-project"
    project.mkdir(parents=True)
    (root / "state").mkdir()
    (root / demo_workflow.CONFIG).write_text(json.dumps({
        "demo": True, "instance_id": "synthetic-service-test", "project_path": str(project),
    }))
    return root, project


def capture(root, project, index=0):
    event = make_event(
        tool="codex", project_path=str(project), project_id=resolve_project_id(project).project_id,
        event_type="bugfix", task="Synthetic example: inspect then verify the demo task",
        event_id=f"synthetic-event-{index}", changes=[f"Synthetic bounded change {index}"],
        verification=[f"Synthetic test assertion {index} passed"], tags=["synthetic-service-test"],
    )
    inbox.submit_event(root, event)
    return event


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_normal_runtime_identity_is_read_only_and_demo_actions_fail_closed(tmp_path):
    before = files(tmp_path)
    status = demo_workflow.runtime_status(tmp_path)
    assert status["demo"] is False
    assert status["project"] is None
    assert not any(status["capabilities"].values())
    assert files(tmp_path) == before
    with pytest.raises(ValueError, match="isolated demo"):
        demo_workflow.workflow_collect(tmp_path)
    assert files(tmp_path) == before


def test_personal_runtime_native_status_is_preserved_without_demo_normalization(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    raw = {"codex": {"readback_verified": True, "release_id": "personal-release"},
           "claude_code": {"readback_verified": False, "task_completed": True}}
    (state / "demo-native-status.json").write_text(json.dumps(raw))
    before = files(tmp_path)
    result = demo_workflow.runtime_status(tmp_path)
    assert result["demo"] is False
    assert result["native_status"] == raw
    assert "historical_readback_verified" not in result["native_status"]["codex"]
    assert files(tmp_path) == before


def test_demo_collect_review_publish_preview_is_a_separate_explicit_sequence(demo):
    root, project = demo
    events = [capture(root, project, index) for index in range(3)]
    collected = demo_workflow.workflow_collect(root)
    assert collected["status"] == "collected"
    assert collected["published"] is False
    assert collected["release_id"] is None
    rows = demo_workflow.candidates(root)["items"]
    assert len(rows) == 1
    row = rows[0]
    assert row["can_review"] is True
    assert row["state"] == "pending_review"
    assert set(row["evidence_ids"]) == {event["event_id"] for event in events}
    assert row["project_ids"] == [resolve_project_id(project).project_id]

    first = demo_workflow.publish(root)
    snapshot = unified_status(root)
    assert snapshot["workflow"]["workflows"] == []
    assert snapshot["memory"]["total_count"] == 6  # Three source facts and three records without invented task identity.
    assert len(snapshot["workflow"]["records"]) == 3
    review = demo_workflow.workflow_review(root, row["id"], "accept")
    assert review["status"] == "accepted"
    assert review["published"] is False
    assert load_published_memory(root)["release_id"] == first["release_id"]
    second = demo_workflow.publish(root)
    assert second["release_id"] != first["release_id"]
    snapshot = unified_status(root)
    assert len(snapshot["workflow"]["workflows"]) == 1
    assert snapshot["workflow"]["workflows"][0]["steps"] == []
    assert snapshot["workflow"]["records"]  # Observed work is automatic, before policy review.

    before = files(root)
    preview = demo_workflow.context_preview(root, "claude-code")
    assert preview["status"] == "prepared"
    assert preview["host_read_verified"] is False
    assert preview["release_id"] == second["release_id"]
    assert any(claim.get("candidate_id") == row["id"] for claim in preview["claims"])
    assert files(root) == before
    assert not (root / "wiki/global").exists()


def test_context_preview_rejects_unknown_tools_without_receipts(demo):
    root, _ = demo
    before = files(root)
    with pytest.raises(ValueError, match="Unknown tool"):
        demo_workflow.context_preview(root, "made-up-host")
    assert files(root) == before


def test_collect_rejects_an_external_project_before_ingesting(demo, tmp_path):
    root, _ = demo
    external = tmp_path / "other-project"
    external.mkdir()
    capture(root, external)
    before = files(root)
    with pytest.raises(ValueError, match="unauthorized project"):
        demo_workflow.workflow_collect(root)
    assert files(root) == before


def _restored_demo_with_history(tmp_path, *, bind=True):
    from flowmory import backup, local_tools, restore_activation

    root = tmp_path / "restored-data"
    root.mkdir()
    target = tmp_path / "new-project"
    target.mkdir()
    source = tmp_path / "snapshot-source"
    (source / "state").mkdir(parents=True)
    (source / "raw/events/processed/2026-10-19").mkdir(parents=True)
    old_path = "/synthetic/old-machine/project"
    source_id = "git-restored-synthetic"
    (source / "state/project-map.json").write_text(json.dumps({old_path: source_id}))
    (source / "state/approved-project-map.json").write_text("{}")
    event = make_event(
        tool="codex", project_path=old_path, project_id=source_id,
        event_type="bugfix", task="Synthetic restored history",
        changes=["Synthetic change"], verification=["Synthetic check passed"],
        event_id="synthetic-restored-event",
    )
    event["owner_id"] = "local-user:old-machine"
    event_path = source / "raw/events/processed/2026-10-19/synthetic-restored-event.json"
    event_path.write_text(json.dumps(event, ensure_ascii=False))
    manifest = backup.create_backup_manifest(source)
    staged = tmp_path / "staged-snapshot"
    staged.mkdir()
    for directory in backup.SAFE_DIRS:
        if (source / directory).is_dir():
            shutil.copytree(source / directory, staged / directory)
    (staged / backup.MANIFEST_FILENAME).write_text(json.dumps(manifest))

    (root / "state").mkdir()
    (root / "state/demo-config.json").write_text(json.dumps({
        "demo": True, "instance_id": "synthetic-restored-demo",
        "project_path": str(target), "allowed_binding_roots": [str(tmp_path)],
    }))
    job_id = "rst_0123456789abcdef"
    restore_activation.activate(
        root, staged, job_id=job_id, backup_id="backup-synthetic", manifest=manifest,
    )
    if bind:
        plan = local_tools.plan_tool_binding(
            root, "codex-app", project_path=target, restore_job_id=job_id,
            source_project_id=source_id,
        )
        local_tools.apply_tool_binding(root, plan["plan_hash"])
    return root, target, source_id, event_path.relative_to(source), job_id


def test_restored_history_uses_approved_identity_and_snapshot_hash(tmp_path):
    root, _target, source_id, _relative, _job_id = _restored_demo_with_history(tmp_path)
    from flowmory import evidence, memory_federation, recall
    from flowmory.user_scope import ensure_user_scope

    event_path = root / "raw/events/processed/2026-10-19/synthetic-restored-event.json"
    event = json.loads(event_path.read_text())
    digest = evidence.event_content_sha256(event)
    owner_id = ensure_user_scope(root, create=False)

    status = demo_workflow.runtime_status(root)
    assert status["project"]["id"] == source_id
    accepted_root, project = demo_workflow._demo(root)
    assert accepted_root == root.resolve()
    assert project["id"] == source_id
    collected = demo_workflow.workflow_collect(root)
    assert collected["status"] == "collected"
    assert collected["candidate_count"] == 0  # One observation is not enough to infer a workflow.
    assert (root / "raw/events/processed/2026-10-19/synthetic-restored-event.json").is_file()
    assert evidence.resolve_processed_event(
        root, event_id=event["event_id"], content_sha256=digest,
        owner_id=owner_id, project_id=source_id,
    )[0] == event_path
    assert [row["event_id"] for row in recall._load_events(root, source_id, include_cross_project=False)] == [
        event["event_id"]
    ]
    assert event["event_id"] in memory_federation._admitted_events(root, owner_id=owner_id)


def test_restored_history_rejects_tampering_after_activation(tmp_path):
    root, _target, _source_id, relative, _job_id = _restored_demo_with_history(tmp_path)
    event_path = root / "raw/events" / relative.relative_to("raw/events")
    event = json.loads(event_path.read_text())
    event["task"] = "Modified after restore"
    event_path.write_text(json.dumps(event))

    with pytest.raises(ValueError, match="unauthorized project"):
        demo_workflow._demo(root)


def test_restored_history_requires_human_applied_binding(tmp_path):
    root, _target, _source_id, _relative, _job_id = _restored_demo_with_history(tmp_path, bind=False)

    with pytest.raises(ValueError, match="unauthorized project"):
        demo_workflow._demo(root)


def test_demo_does_not_publish_copied_personal_snapshots(demo):
    root, _ = demo
    snapshot = root / "raw/tool-snapshots/codex/current/memory.md"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("Synthetic file standing for a disallowed native snapshot")
    before = files(root)
    with pytest.raises(ValueError, match="native memory snapshots"):
        demo_workflow.publish(root)
    assert files(root) == before


def test_review_rejects_global_promotion_and_dispatches_analyzed_queue(demo):
    root, project = demo
    event = capture(root, project)
    demo_workflow.workflow_collect(root)
    candidate = memory_compiler.Candidate(
        candidate_id="synthetic-analysis", kind="summary", claim="Synthetic reviewed fact",
        scope=(event["project_id"],), evidence_ids=(event["event_id"],), state="analyzed",
    )
    memory_compiler.save_candidate(root, candidate)
    row = demo_workflow.candidates(root)["items"][0]
    assert row["queue"] == "analysis" and row["can_review"]
    with pytest.raises(ValueError, match="accept or reject"):
        demo_workflow.workflow_review(root, candidate.candidate_id, "promote")
    with pytest.raises(ValueError, match="Invalid candidate"):
        demo_workflow.workflow_review(root, "../private", "accept")
    result = demo_workflow.workflow_review(root, candidate.candidate_id, "reject")
    assert result["candidate"]["state"] == "rejected"
    assert not demo_workflow.candidates(root)["items"][0]["can_review"]
    assert not (root / "wiki/global").exists()


def test_collect_limits_work_before_any_mutation(demo, monkeypatch):
    root, project = demo
    capture(root, project, 1)
    capture(root, project, 2)
    monkeypatch.setattr(demo_workflow, "MAX_EVENTS", 1)
    before = files(root)
    with pytest.raises(ValueError, match="limited to"):
        demo_workflow.workflow_collect(root)
    assert files(root) == before


def test_demo_actions_cannot_write_through_external_data_symlinks(demo, tmp_path):
    root, _ = demo
    external = tmp_path / "non-demo-data"
    external.mkdir()
    (root / "raw").symlink_to(external, target_is_directory=True)
    before = files(external)
    with pytest.raises(ValueError, match="isolated data root"):
        demo_workflow.publish(root)
    assert files(external) == before


@pytest.mark.parametrize("tool", ["codex", "claude-code"])
@pytest.mark.parametrize("problem", ["stale", "no_callback"])
@pytest.mark.parametrize("historical", [False, True])
def test_runtime_native_readback_uses_current_delivery_gate_without_changing_evidence(demo, tool, problem, historical):
    """Native-shaped synthetic callbacks test normalization, not real host use."""
    from flowmory import lifecycle, local_tools
    from flowmory.memory_federation import RELEASE_PATH
    root, project = demo
    if problem == "stale":
        lifecycle.start(root, tool=tool, project_path=project, session_id="synthetic-native-session",
                        source="native-hook", host_proof={
                            "integration": "codex-hook" if tool == "codex" else "claude-code-hook",
                            "event": "SessionStart", "session_id": "synthetic-native-session",
                        })
    evidence = root / "state/synthetic-controller-readback.json"
    evidence.write_text('{"synthetic_test":true}')
    (root / RELEASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / RELEASE_PATH).write_text(json.dumps({"release_id": "release-current"}))
    status = root / "state/demo-native-status.json"
    key = tool.replace("-", "_")
    status.write_text(json.dumps({key: {
        "session_id": "synthetic-native-session", "release_id": "release-old" if problem == "stale" else "release-current",
        "readback_verified": historical, "readback_evidence_path": "state/synthetic-controller-readback.json",
    }}))
    before = files(root)
    expected = [{"tool_id": tool}]
    local_tools._demo_delivery(root, expected)
    record = demo_workflow.runtime_status(root)["native_status"][key]
    assert record["readback_verified"] is False
    assert record["readback_verified"] is expected[0]["readback_verified"]
    assert record["historical_readback_verified"] is historical
    assert files(root) == before
