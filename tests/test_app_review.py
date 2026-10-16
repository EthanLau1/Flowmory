"""Protocol regressions use fictional results; real App acceptance is separate."""
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

from flowmory import app_review, backup, demo_workflow, handoff, inbox
from flowmory.demo_native import prepare_demo
from flowmory.events import make_event
from flowmory.memory_federation import RELEASE_PATH
from flowmory.project_id import load_project_map


@pytest.fixture
def run(monkeypatch):
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="flowmory-app-unit-") as folder:
        manifest = prepare_demo(Path(folder), runtime_python=Path(sys.executable))
        monkeypatch.setenv("FLOWMORY_GLOBAL_PATH", manifest["paths"]["demo_contract"])
        root = Path(manifest["data_root"])
        handoff.create_handoff(root, project_id=manifest["project_id"], task_id="unit-task",
            objective="Fictional calculator continuation", current_state="Lists implemented",
            decisions=("handoff_reference=11111111-1111-4111-8111-111111111111",),
            next_action="Add generator and Decimal checks", source_tool="claude-code")
        Path(manifest["project_path"], "calculator.py").write_text("def sum_values(values):\n    return sum(values)\n")
        yield manifest, root


def result(prepared):
    return {"task_id": prepared["task_id"], "consumed_reference": prepared["reference"],
            "consumed_release": prepared["release_id"], "consumed_source_tool": "claude-code",
            "changes": ["Synthetic unit-test result"], "session_id": "synthetic-app-session"}


def test_prepare_requires_explicit_approval_and_contains_live_handoff(run):
    manifest, root = run
    with pytest.raises(ValueError, match="approval"):
        app_review.prepare_app(manifest, approved=False)
    assert not (root / "state/app-review.json").exists()
    prepared = app_review.prepare_app(manifest, approved=True)
    text = Path(prepared["context_path"]).read_text()
    assert prepared["reference"] in text and prepared["release_id"] in text
    assert prepared["task_id"] in text and "claude-code" in text
    assert not demo_workflow.runtime_status(root)["native_status"].get("codex_app")


def test_existing_instructions_reject_preparation_before_any_publication(run):
    manifest, root = run
    project = Path(manifest["project_path"])
    (project / "AGENTS.md").write_text("Existing instructions\n")
    (project / "FLOWMORY-CONTEXT.md").write_text("Existing context\n")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match="Existing"):
        app_review.prepare_app(manifest, approved=True)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    assert (project / "AGENTS.md").read_text() == "Existing instructions\n"
    assert (project / "FLOWMORY-CONTEXT.md").read_text() == "Existing context\n"


def test_app_result_checks_context_and_independent_calculation(run):
    manifest, root = run
    prepared = app_review.prepare_app(manifest, approved=True)
    bad = result(prepared); bad["consumed_release"] = "wrong-version"
    with pytest.raises(ValueError, match="context"):
        app_review.verify_app(manifest, bad)
    assert not (root / "state/demo-native-status.json").exists()
    saved = app_review.verify_app(manifest, result(prepared))
    assert saved["app_result_verified"] is True and saved["task_completed"] is True
    assert saved["app_context_verified"] is False
    assert saved["readback_verified"] is False and saved["native_callback_verified"] is False
    assert saved["controller_test_exit_code"] == 0
    assert saved["host_surface"] == "codex-app"
    assert saved["context_delivery_method"] == "explicit-project-context-read"
    status = demo_workflow.runtime_status(root)["native_status"]["codex_app"]
    assert status["app_result_verified"] is True
    Path(manifest["project_path"], "calculator.py").write_text("def sum_values(values):\n    return 0\n")
    invalid = demo_workflow.runtime_status(root)["native_status"]["codex_app"]
    assert invalid["app_result_verified"] is False and invalid["task_completed"] is False
    assert invalid["historical_task_completed"] is True and invalid["evidence_status"] == "stale"


def test_bad_code_or_changed_context_cannot_pass_app_verification(run):
    manifest, _root = run
    prepared = app_review.prepare_app(manifest, approved=True)
    Path(manifest["project_path"], "calculator.py").write_text("def sum_values(values):\n    return 0\n")
    with pytest.raises(ValueError, match="calculator"):
        app_review.verify_app(manifest, result(prepared))
    Path(prepared["context_path"]).write_text("changed context")
    with pytest.raises(ValueError, match="context"):
        app_review.verify_app(manifest, result(prepared))


def test_durable_app_record_requires_evidence_not_success_booleans(run):
    manifest, root = run
    prepared = app_review.prepare_app(manifest, approved=True)
    app_review.verify_app(manifest, result(prepared))
    status_path = root / "state/demo-native-status.json"
    saved = json.loads(status_path.read_text())
    evidence = root / saved["codex_app"]["evidence_path"]
    evidence.write_text("tampered")
    record = demo_workflow.runtime_status(root)["native_status"]["codex_app"]
    assert record["app_context_verified"] is False and record["task_completed"] is False
    assert record["historical_task_completed"] is False and record["evidence_status"] == "invalid"


def test_changed_status_cannot_reuse_an_unchanged_proof(run):
    manifest, root = run
    prepared = app_review.prepare_app(manifest, approved=True)
    app_review.verify_app(manifest, result(prepared))
    status_path = root / "state/demo-native-status.json"
    saved = json.loads(status_path.read_text())
    saved["codex_app"]["session_id"] = "Changed session"
    status_path.write_text(json.dumps(saved))
    record = demo_workflow.runtime_status(root)["native_status"]["codex_app"]
    assert record["app_result_verified"] is False and record["task_completed"] is False


@pytest.fixture
def restored(run):
    """Fictional activation audit; this fixture does not run a native host."""
    source, source_root = run
    event = make_event(tool="claude-code", project_path=source["project_path"],
        project_id=source["project_id"], event_type="bugfix", event_id="synthetic-restored-source-event",
        task="Synthetic source-path calculator observation",
        changes=["Synthetic reported list handling; no native host was executed"],
        verification=["Synthetic report only"], source={"kind": "synthetic-restored-unit-event"})
    event["verification_status"] = "reported"
    inbox.submit_event(source_root, event)
    prepared = app_review.prepare_app(source, approved=True)
    app_review.verify_app(source, result(prepared))
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="flowmory-restored-app-unit-") as directory:
        target = prepare_demo(Path(directory), runtime_python=Path(sys.executable))
        root = Path(target["data_root"])
        config = json.loads((root / "state/demo-config.json").read_text())
        for bucket in ("wiki", "projects", "state", "raw"):
            if (source_root / bucket).exists():
                shutil.copytree(source_root / bucket, root / bucket, dirs_exist_ok=True)
        hashes = {str(path.relative_to(root)): app_review.digest(path)
                  for path in root.rglob("*") if path.is_file()}
        app_review.save(root / "state/demo-config.json", config)
        receipt = {"schema_version": 1, "restore_job_id": "rst_1234567890abcdef", "approved": True,
                   "status": "awaiting_host_readback", "data_root": str(root),
                   "backup_id": "synthetic-snapshot", "activated_at": "2026-10-14T00:00:00Z",
                   "target_demo_config": config,
                   "manifest": {"file_hashes": hashes, "bundle_sha256": "synthetic-only"}}
        receipt_path = root / ".restore-transactions/rst_1234567890abcdef/activation.json"
        app_review.save(receipt_path, receipt)
        yield target, root, source, prepared, receipt_path


def prepare_restored(target, source, **kwargs):
    return app_review.prepare_restored_app(target, approved=True, restore_job_id="rst_1234567890abcdef",
        source_project_id=source["project_id"], **kwargs)


def test_restored_context_preserves_source_task_and_release_without_republication(restored):
    target, root, source, original, _ = restored
    handoff_path = handoff._active_path(root, project_id=source["project_id"])
    before = {path: path.read_bytes() for path in (handoff_path, root / RELEASE_PATH)}
    assert demo_workflow.runtime_status(root)["native_status"]["codex_app"]["task_completed"] is False
    prepared = prepare_restored(target, source)
    assert prepared["task_id"] == original["task_id"]
    assert prepared["release_id"] == original["release_id"]
    assert prepared["reference"] == original["reference"]
    assert prepared["project_path"] == target["project_path"]
    assert load_project_map(root)[target["project_path"]] == source["project_id"]
    assert all(path.read_bytes() == content for path, content in before.items())
    context = Path(prepared["context_path"]).read_text()
    assert all(str(prepared[key]) in context for key in ("task_id", "release_id", "reference", "restore_job_id"))
    assert "Project code is separate" in context
    status = demo_workflow.runtime_status(root)["native_status"]["codex_app"]
    assert status["historical_task_completed"] is True and status["task_completed"] is False


def test_approved_restored_context_preserves_old_event_paths_without_relaxing_demo_api(restored):
    target, root, source, original, _ = restored
    events = list((root / "raw/events/processed").rglob("*.json"))
    assert events and all(json.loads(path.read_text())["project_path"] == source["project_path"] for path in events)
    assert source["project_path"] != target["project_path"]
    before = {path: path.read_bytes() for path in events}
    with pytest.raises(ValueError, match="unauthorized project"):
        demo_workflow.context_preview(root, "codex-app")
    prepared = prepare_restored(target, source)
    assert prepared["task_id"] == original["task_id"] and prepared["release_id"] == original["release_id"]
    assert all(path.read_bytes() == value for path, value in before.items())
    with pytest.raises(ValueError, match="unauthorized project"):
        demo_workflow.context_preview(root, "codex-app")


@pytest.mark.parametrize("problem", ["unapproved", "staged", "root", "target", "task", "release", "symlink"])
def test_restored_preparation_rejects_invalid_activation_before_writes(restored, problem):
    target, root, source, _, receipt_path = restored
    receipt = json.loads(receipt_path.read_text())
    if problem == "unapproved":
        receipt["approved"] = False
    elif problem == "staged":
        receipt["status"] = "staged"
    elif problem == "root":
        receipt["data_root"] = source["data_root"]
    elif problem == "target":
        receipt["target_demo_config"]["project_path"] = source["project_path"]
    elif problem == "task":
        handoff_path = handoff._active_path(root, project_id=source["project_id"])
        handoff_path.write_text(handoff_path.read_text().replace("unit-task", "changed-task"))
    elif problem == "release":
        release = json.loads((root / RELEASE_PATH).read_text())
        (root / release["path"]).write_text("{}")
    if problem == "symlink":
        copy = receipt_path.with_name("real.json")
        receipt_path.rename(copy)
        receipt_path.symlink_to(copy)
    else:
        app_review.save(receipt_path, receipt)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    with pytest.raises(ValueError):
        prepare_restored(target, source)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    assert not Path(target["project_path"], "FLOWMORY-CONTEXT.md").exists()


def test_restored_result_requires_reported_snapshot_and_fresh_session(restored):
    target, root, source, _, receipt_path = restored
    prepared = prepare_restored(target, source)
    report = result(prepared)
    with pytest.raises(ValueError, match="new session"):
        app_review.verify_app(target, report)
    report.update(consumed_restore_job_id=prepared["restore_job_id"])
    with pytest.raises(ValueError, match="new session"):
        app_review.verify_app(target, report)  # Same fictional old App session.
    report["session_id"] = "synthetic-fresh-app-session"
    Path(target["project_path"], "calculator.py").write_text("def sum_values(values):\n    return sum(values)\n")
    record = app_review.verify_app(target, report)
    assert record["app_result_verified"] is True and record["task_completed"] is True
    assert record["readback_verified"] is False and record["app_context_verified"] is False
    assert app_review.valid_record(root, record)
    receipt_path.write_text(receipt_path.read_text() + "\n")
    assert not app_review.valid_record(root, record)


def test_missing_handoff_fails_original_preparation_without_publication(run):
    manifest, root = run
    handoff._active_path(root, project_id=manifest["project_id"]).unlink()
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match="captured Claude"):
        app_review.prepare_app(manifest, approved=True)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


def test_pending_journal_invalidates_activation_receipt_before_native_validation(restored):
    target, root, source, _, receipt_path = restored
    prepared = prepare_restored(target, source)
    (root / ".restore-transaction.json").write_text('{"committed":true}')
    with pytest.raises(ValueError, match="transaction"):
        app_review.activation_receipt(root, prepared["restore_job_id"])
    assert not app_review.prepared_matches(root, prepared)
    assert receipt_path.is_file()  # Low-level validation rejects without recovering or nesting locks.


@pytest.mark.parametrize("operation", ["prepare", "verify"])
def test_native_entry_recovers_receipt_before_commit_without_context_or_success_writes(restored, operation):
    target, root, source, _, receipt_path = restored
    previous_state = receipt_path.parent / "previous/state"
    previous_state.mkdir(parents=True)
    shutil.copy2(root / "state/demo-config.json", previous_state / "demo-config.json")
    shutil.copy2(root / "state/user-scope.json", previous_state / "user-scope.json")
    (previous_state / "original.txt").write_text("Original target state before the interrupted restore")
    items = (*backup.SAFE_DIRS, backup.MANIFEST_FILENAME)
    journal = root / ".restore-transaction.json"
    journal.write_text(json.dumps({"restore_job_id": "rst_1234567890abcdef", "committed": False,
                                  "original": {name: name == "state" for name in items}}))
    with pytest.raises(OSError):
        if operation == "prepare":
            prepare_restored(target, source)
        else:
            app_review.verify_app(target, {})
    assert not journal.exists()
    assert not receipt_path.exists()
    assert json.loads((receipt_path.parent / "rollback.json").read_text())["status"] == "rolled_back"
    assert (root / "state/original.txt").read_text() == "Original target state before the interrupted restore"
    assert not (root / "state/app-review.json").exists()
    assert not (root / "state/native-review/app-result.json").exists()
    assert not Path(target["project_path"], "AGENTS.md").exists()
    assert not Path(target["project_path"], "FLOWMORY-CONTEXT.md").exists()


def claude_report():
    return {"task_id": "demo-claude-sum-11111111", "objective": "Fictional numeric-list task",
            "current_state": "Lists implemented", "next_action": "Add generator and Decimal tests",
            "decisions": ["handoff_reference=11111111-1111-4111-8111-111111111111"],
            "changes": ["Synthetic calculator implementation"], "risks": [], "open_questions": []}


def write_native_result(path, text):
    path.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                               "result": text}) + "\n")


def test_single_json_fence_uses_stop_parser_and_still_requires_real_handoff_and_checks(run):
    manifest, root = run
    report = claude_report()
    existing = handoff.load_active(root, project_id=manifest["project_id"])
    handoff.create_handoff(root, project_id=manifest["project_id"], source_tool="claude-code",
        task_id=report["task_id"], objective=report["objective"], current_state=report["current_state"],
        next_action=report["next_action"], decisions=report["decisions"], supersedes=existing.handoff_id)
    output = Path(manifest["run_dir"]) / "synthetic-native-output.jsonl"
    write_native_result(output, "```json\n" + json.dumps(report) + "\n```")
    native = {"exit_code": 0, "session_id": "synthetic-claude-session", "output_log": str(output)}
    prompt = "Use demo-claude-sum-11111111 with handoff reference 11111111-1111-4111-8111-111111111111"
    parsed = app_review.claude_result(output)
    assert parsed["report_status"] == "unverified"
    record = app_review.record_claude(manifest, native, prompt)
    assert record["task_id"] == report["task_id"] and record["controller_test_exit_code"] == 0
    assert "Ran 3 tests" in record["controller_checks"]
    handoff._active_path(root, project_id=manifest["project_id"]).unlink()
    with pytest.raises(ValueError, match="Stop hook"):
        app_review.record_claude(manifest, native, prompt)


@pytest.mark.parametrize("problem", ["two-fences", "unterminated-fence", "malformed", "missing-task"])
def test_native_result_rejects_ambiguous_or_malformed_final_report(tmp_path, problem):
    text = json.dumps(claude_report())
    if problem == "two-fences":
        text = "```json\n" + text + "\n```\n```json\n" + text + "\n```"
    elif problem == "unterminated-fence":
        text = "```json\n" + text
    elif problem == "malformed":
        text = "```json\n{not-json}\n```"
    else:
        text = json.dumps({"decisions": []})
    output = tmp_path / "synthetic-native-output.jsonl"
    write_native_result(output, text)
    with pytest.raises(ValueError, match="bounded structured"):
        app_review.claude_result(output)
