import pytest
from flowmory import local_tools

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

def test_workflow_status_filters_project(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    # When no matching events exist, recent_results is empty or preserved
    summary = local_tools.workflow_status(root, project_id="nonexistent-proj")
    assert isinstance(summary, dict)
    assert "current_project" in summary
