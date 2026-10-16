"""Thin review CLIs use only a fictional calculator in a disposable run."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from flowmory import handoff
from flowmory.demo_native import prepare_demo

REPO = Path(__file__).resolve().parents[1]


def test_explicit_app_cli_approval_and_report_preserve_native_pending(monkeypatch):
    with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="alignment-review-") as folder:
        manifest = prepare_demo(Path(folder), runtime_python=Path(sys.executable))
        root = Path(manifest["data_root"])
        monkeypatch.setenv("FLOWMORY_GLOBAL_PATH", manifest["paths"]["demo_contract"])
        handoff.create_handoff(root, project_id=manifest["project_id"], task_id="synthetic-cli-task",
            objective="Fictional calculator continuation", current_state="Lists implemented",
            decisions=("handoff_reference=11111111-1111-4111-8111-111111111111",),
            next_action="Add generator and Decimal checks", source_tool="claude-code")
        Path(manifest["project_path"], "calculator.py").write_text("def sum_values(values):\n    return sum(values)\n")
        manifest_path = Path(manifest["run_dir"]) / "manifest.json"
        manifest_path.write_text(json.dumps(manifest))
        command = [sys.executable, str(REPO / "scripts/review-native.py")]
        refused = subprocess.run([*command, "prepare-app", "--manifest", str(manifest_path)], capture_output=True, text=True)
        assert refused.returncode == 1
        assert "approval" in refused.stderr
        assert not (root / "state/app-review.json").exists()
        prepared = subprocess.run([*command, "prepare-app", "--manifest", str(manifest_path), "--approve-handoff"], capture_output=True, text=True)
        assert prepared.returncode == 0, prepared.stderr
        context = json.loads((root / "state/app-review.json").read_text())
        report_path = Path(manifest["run_dir"]) / "app-result.json"
        report_path.write_text(json.dumps({"task_id": context["task_id"], "consumed_reference": context["reference"],
            "consumed_release": context["release_id"], "consumed_source_tool": "claude-code", "session_id": "synthetic-reported-session"}))
        reported = subprocess.run([*command, "report-app", "--manifest", str(manifest_path), "--result", str(report_path)], capture_output=True, text=True)
        assert reported.returncode == 0, reported.stderr
        status = json.loads((root / "state/demo-native-status.json").read_text())["codex_app"]
        assert status["readback_verified"] is False
        assert status["native_callback_verified"] is False
        assert status["app_context_verified"] is False
        assert status["controller_test_exit_code"] == 0
