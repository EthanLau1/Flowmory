"""The reviewer fixture exercises real memory services, not native evidence."""
import json
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path

from flowmory import demo_workflow
from flowmory.unified_view import unified_status

REPO = Path(__file__).resolve().parents[1]


def prepare(base, *, example):
    command = [sys.executable, str(REPO / "scripts/demo-product.py"),
               "--runtime-python", sys.executable, "--base-dir", str(base), "--prepare-only"]
    if example:
        command.append("--review-example")
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    manifest_path = next(line.removeprefix("Manifest: ") for line in result.stdout.splitlines()
                         if line.startswith("Manifest: "))
    return json.loads(Path(manifest_path).read_text())


def test_explicit_example_generates_reviewable_memory_without_native_success():
    with tempfile.TemporaryDirectory(dir="/private/tmp") as directory:
        manifest = prepare(Path(directory), example=True)
        root = Path(manifest["data_root"])
        events = list((root / "raw/events/inbox").rglob("*.json"))
        assert len(events) == 3
        for event_file in events:
            event = json.loads(event_file.read_text())
            assert event["source"]["kind"] == "synthetic-review-example"
            assert event["verification_status"] == "reported"
            assert "Synthetic" in event["task"]
            assert not event.get("source", {}).get("host_proof")
        report = demo_workflow.workflow_collect(root)
        assert len(report["processed"]) == 3
        rows = demo_workflow.candidates(root)["items"]
        assert len(rows) == 1 and rows[0]["can_review"]
        demo_workflow.publish(root)
        assert unified_status(root)["workflow"]["workflows"] == []
        demo_workflow.workflow_review(root, rows[0]["id"], "accept")
        publication = demo_workflow.publish(root)
        assert len(unified_status(root)["workflow"]["workflows"]) == 1
        preview = demo_workflow.context_preview(root, "claude-code")
        assert preview["release_id"] == publication["release_id"]
        assert any(claim.get("candidate_id") == rows[0]["id"] for claim in preview["claims"])
        assert preview["host_read_verified"] is False
        assert not (root / "state/demo-native-status.json").exists()


def test_example_refuses_existing_data_without_overwriting_it():
    import pytest

    from flowmory.review_example import seed_review_example

    with tempfile.TemporaryDirectory(dir="/private/tmp") as directory:
        manifest = prepare(Path(directory), example=False)
        root = Path(manifest["data_root"])
        (root / "wiki").mkdir()
        existing = root / "wiki/existing.md"
        existing.write_text("Do not replace existing runtime data")
        with pytest.raises(ValueError, match="fresh isolated"):
            seed_review_example(root)
        assert existing.read_text() == "Do not replace existing runtime data"
        assert not list((root / "raw/events").rglob("*.json"))


def test_default_remains_empty_and_rejected_example_does_not_become_workflow():
    with tempfile.TemporaryDirectory(dir="/private/tmp") as directory:
        empty = prepare(Path(directory), example=False)
        assert not list((Path(empty["data_root"]) / "raw/events").rglob("*.json"))
        example = prepare(Path(directory), example=True)
        root = Path(example["data_root"])
        demo_workflow.workflow_collect(root)
        row = demo_workflow.candidates(root)["items"][0]
        demo_workflow.workflow_review(root, row["id"], "reject")
        demo_workflow.publish(root)
        assert unified_status(root)["workflow"]["workflows"] == []


def test_demo_gateway_uses_only_its_local_contract(monkeypatch):
    import os

    with tempfile.TemporaryDirectory(dir="/private/tmp") as directory:
        script = runpy.run_path(str(REPO / "scripts/demo-product.py"))
        monkeypatch.setenv("FLOWMORY_GLOBAL_PATH", "/synthetic-external-contract-must-not-be-read")
        monkeypatch.setattr(sys, "argv", ["demo-product.py", "--runtime-python", sys.executable,
                                        "--base-dir", directory, "--review-example"])
        reached = []

        def check_server(root, **kwargs):
            assert os.environ["FLOWMORY_GLOBAL_PATH"] == str(root / "GLOBAL.md")
            assert (root / "GLOBAL.md").is_file()
            reached.append(root)

        monkeypatch.setitem(script["main"].__globals__, "serve_gateway", check_server)
        script["main"]()
        assert reached
