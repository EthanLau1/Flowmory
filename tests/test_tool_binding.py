import json

import pytest
from flowmory import local_tools
from flowmory.project_id import load_approved_project_map, load_project_map, save_project_map

def test_app_path_is_never_written(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    app_path = tmp_path / "FakeEditor.app"
    app_path.mkdir()
    
    info = local_tools.resolve_tool_input(root, str(app_path))
    assert info["kind"] == "app"
    assert info["can_write_config"] is False
    assert "Cannot write configuration inside application bundle" in info["reason"]
    
    with pytest.raises(ValueError, match="Cannot bind to application bundle"):
        local_tools.plan_tool_binding(root, "cursor", info["location_id"], project_path=app_path)

def test_unknown_tool_id_cannot_bind(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    project = tmp_path / "my_proj"
    project.mkdir()
    
    with pytest.raises(ValueError, match="Unknown tool_id: unknown_agent"):
        local_tools.plan_tool_binding(root, "unknown_agent", "loc1", project_path=project)

def test_plan_and_apply_tool_binding(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    project = tmp_path / "test_project"
    project.mkdir()
    
    plan = local_tools.plan_tool_binding(root, "cursor", "loc_abc", project_path=project)
    assert plan["status"] == "installation_planned"
    assert "plan_hash" in plan
    assert len(plan["files_to_write"]) == 2
    
    # Tamper with plan hash should fail
    with pytest.raises(ValueError, match="Plan hash mismatch"):
        local_tools.apply_tool_binding(root, "invalid_hash", plan)
        
    # Apply valid plan
    receipt = local_tools.apply_tool_binding(root, plan["plan_hash"], plan)
    assert receipt["status"] == "configured"
    assert receipt["verified"] is False
    assert (project / ".cursorrules").is_file()
    assert (project / ".cursor" / "rules" / "flowmory.mdc").is_file()
    assert (project / "CLAUDE.md").exists() is False  # Only selected tool installed


def _approved_restore(root, source_project_id="source-project"):
    mapping_path = root / "state" / "project-map.json"
    mapping_path.parent.mkdir(parents=True, exist_ok=True)
    save_project_map(root, {"/old/machine/project": source_project_id})
    receipt_path = root / ".restore-transactions" / "rst_0123456789abcdef" / "activation.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps({
        "schema_version": 1,
        "restore_job_id": "rst_0123456789abcdef",
        "status": "awaiting_host_readback",
        "approved": True,
        "data_root": str(root.resolve()),
        "backup_id": "backup-example",
        "activated_at": "2026-01-01T00:00:00+00:00",
        "manifest": {"file_hashes": {}},
    }))
    return "rst_0123456789abcdef", source_project_id


def test_restored_binding_plan_and_receipt_keep_source_and_target_identity(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    target = tmp_path / "new_project"
    target.mkdir()
    restore_job_id, source_project_id = _approved_restore(root)

    plan = local_tools.plan_tool_binding(
        root, "cursor", "target-location", project_path=target,
        restore_job_id=restore_job_id, source_project_id=source_project_id,
    )
    receipt = local_tools.apply_tool_binding(root, plan["plan_hash"])

    assert plan["restore_job_id"] == restore_job_id
    assert plan["source_project_id"] == source_project_id
    assert plan["target_project_path"] == str(target.resolve())
    assert receipt["restore_job_id"] == restore_job_id
    assert receipt["source_project_id"] == source_project_id
    assert load_project_map(root)[str(target.resolve())] == source_project_id
    assert load_approved_project_map(root)[str(target.resolve())] == source_project_id


def test_restored_binding_rechecks_source_mapping_before_apply(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    target = tmp_path / "new_project"
    target.mkdir()
    restore_job_id, source_project_id = _approved_restore(root)
    plan = local_tools.plan_tool_binding(
        root, "cursor", project_path=target,
        restore_job_id=restore_job_id, source_project_id=source_project_id,
    )
    save_project_map(root, {"/old/machine/project": "changed-source"})

    with pytest.raises(ValueError, match="Source project mapping changed after preview"):
        local_tools.apply_tool_binding(root, plan["plan_hash"])

    assert not (target / ".cursorrules").exists()
    assert load_project_map(root) == {"/old/machine/project": "changed-source"}


def test_restored_binding_failure_leaves_no_project_mapping(tmp_path, monkeypatch):
    root = tmp_path / "data_root"
    root.mkdir()
    target = tmp_path / "new_project"
    target.mkdir()
    restore_job_id, source_project_id = _approved_restore(root)
    plan = local_tools.plan_tool_binding(
        root, "cursor", project_path=target,
        restore_job_id=restore_job_id, source_project_id=source_project_id,
    )
    write_json = local_tools._write_json

    def fail_receipt(path, value):
        if path.name == "cursor.json":
            raise OSError("injected receipt failure")
        return write_json(path, value)

    monkeypatch.setattr(local_tools, "_write_json", fail_receipt)

    with pytest.raises(ValueError, match="rolled back"):
        local_tools.apply_tool_binding(root, plan["plan_hash"])

    assert load_project_map(root) == {"/old/machine/project": source_project_id}
    assert not (target / ".cursorrules").exists()
    assert not (root / local_tools.RECEIPTS_DIR / "cursor.json").exists()

def test_workflow_status_filters_project(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    # When no matching events exist, recent_results is empty or preserved
    summary = local_tools.workflow_status(root, project_id="nonexistent-proj")
    assert isinstance(summary, dict)
    assert "current_project" in summary
