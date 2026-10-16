"""Review status must not treat stale or missing evidence as current success."""
import json

from flowmory.demo_workflow import runtime_status


def test_missing_app_review_evidence_demotes_success_without_rewriting_source(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "demo-config.json").write_text(json.dumps({"demo": True, "project_path": str(project)}))
    path = state / "demo-native-status.json"
    path.write_text(json.dumps({"codex_app": {
        "review_method": "explicit-app-result", "task_completed": True,
        "app_result_verified": True, "app_context_verified": True,
        "controller_test_exit_code": 0, "test_exit_code": 0,
        "readback_verified": False, "native_callback_verified": False,
    }}))
    before = path.read_bytes()
    record = runtime_status(tmp_path)["native_status"]["codex_app"]
    assert record["task_completed"] is False
    assert record["app_result_verified"] is False
    assert record["app_context_verified"] is False
    assert record["controller_test_exit_code"] is None
    assert record["evidence_status"] == "invalid"
    assert path.read_bytes() == before
