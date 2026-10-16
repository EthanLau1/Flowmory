"""Health snapshot tests."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from flowmory import health, ingest
from flowmory.audit import AuditReport
from flowmory.cycle_receipt import CycleReceiptV2, write_cycle_receipt
from flowmory.events import make_event


def _seed_events(root: Path) -> None:
    for tool in ("claude-code", "codex", "shell"):
        for i in range(2):
            event = make_event(
                tool=tool,
                project_path=str(root),
                project_id=f"git-{tool}-{i}",
                event_type="workflow_observation",
                task=f"{tool}-{i}",
            )
            inbox_dir = root / "raw" / "events" / "inbox" / "2026-07-11"
            inbox_dir.mkdir(parents=True, exist_ok=True)
            (inbox_dir / f"{event['event_id']}.json").write_text(
                json.dumps(event, ensure_ascii=False), encoding="utf-8"
            )
    ingest.run(root, with_lock=False)


def test_health_records_each_tool(tmp_path: Path) -> None:
    _seed_events(tmp_path)
    snapshot = health.collect_and_write(tmp_path)
    tools = {t.tool for t in snapshot.tools}
    assert {"claude-code", "codex", "shell"} <= tools
    payload = json.loads((tmp_path / "state" / "health.json").read_text(encoding="utf-8"))
    assert payload["status"] in {"healthy", "degraded", "failed", "unknown"}
    assert "tools" in payload
    assert payload["inbox_counts"]["processed"] >= 6


def test_health_with_empty_inbox(tmp_path: Path) -> None:
    snapshot = health.collect_and_write(tmp_path)
    assert snapshot.status in {"healthy", "degraded", "failed", "unknown"}
    assert snapshot.inbox_counts["inbox"] == 0


def test_standalone_health_counts_its_own_eval_as_verified(tmp_path: Path, monkeypatch) -> None:
    report = AuditReport(tmp_path, 0, 0, 0, 2, 2)
    monkeypatch.setattr(health, "run_audit", lambda *args, **kwargs: report)

    summary = health._audit_summary(tmp_path)

    assert summary["eval_verified"] is True
    assert summary["eval_pass"] == summary["eval_total"] == 2


def test_standalone_health_restores_cycle_proof_from_receipt(tmp_path: Path) -> None:
    receipt = CycleReceiptV2(
        schema_version=2,
        cycle_id="cycle-proof",
        runtime_id="runtime-test",
        started_at="2026-09-25T00:00:00+00:00",
        finished_at="2026-09-25T00:01:00+00:00",
        core_status="success",
        overall_status="success",
        quality={"context_ok": True},
        runtime_import_independent=True,
        exit_code=0,
    )
    write_cycle_receipt(receipt, tmp_path)

    cycle = health.collect(tmp_path).cycle

    assert cycle["context_smoke_ok"] is True
    assert cycle["last_cycle_exit_code"] == 0
    assert cycle["runtime_import_independent"] is True


def test_strict_health_treats_review_items_as_degraded_not_core_failure() -> None:
    snapshot = {
        "infrastructure": {"stale_test_launch_agents": []},
        "data_flow": {"last_cycle_failed": 0},
        "quality": {"audit_ok": False, "error": None},
        "cycle": {"core_status": "success_with_warnings"},
        "inbox_counts": {"inbox": 0},
    }

    assert health._classify(snapshot, strict=True) == health.STATUS_DEGRADED


def test_launchd_status_uses_print_history_for_idle_job(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def _fake_run(cmd, capture_output=False, text=False, timeout=0):
        calls.append(tuple(cmd))
        result = MagicMock()
        if cmd[:2] == ["launchctl", "list"]:
            result.returncode = 0
            result.stdout = "-\t0\tcom.ethan.flowmory.harvest\n"
            return result
        result.returncode = 0
        result.stdout = (
            "gui/501/com.ethan.flowmory.harvest = {\n"
            "\tstate = not running\n"
            "\truns = 3\n"
            "\tlast exit code = 0\n"
            "}\n"
        )
        return result

    monkeypatch.setattr(health, "shutil_which", lambda _: "/bin/launchctl")
    monkeypatch.setattr(health.subprocess, "run", _fake_run)

    status = health._launchd_status()

    assert status["loaded"] is True
    assert status["pid"] is None
    assert status["has_history"] is True
    assert status["last_exit_code"] == 0
    assert status["runs"] == 3
    assert ("launchctl", "print", f"gui/{health.os.getuid()}/com.ethan.flowmory.harvest") in calls


def test_launchd_status_stays_false_when_print_cannot_find_job(monkeypatch) -> None:
    def _fake_run(cmd, capture_output=False, text=False, timeout=0):
        result = MagicMock()
        if cmd[:2] == ["launchctl", "list"]:
            result.returncode = 0
            result.stdout = ""
            return result
        result.returncode = 113
        result.stdout = ""
        return result

    monkeypatch.setattr(health, "shutil_which", lambda _: "/bin/launchctl")
    monkeypatch.setattr(health.subprocess, "run", _fake_run)

    status = health._launchd_status()

    assert status == {"loaded": False, "label": "com.ethan.flowmory.harvest"}


def test_health_detects_test_launch_agent_residue(tmp_path: Path) -> None:
    launch_agents = tmp_path / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True)
    stale = launch_agents / "com.ethan.flowmory.local.plist"
    stale.write_text(
        "<string>/Users/example/Library/Application Support/"
        "flowmory-runtime/test_schedule_runner_uses_loca0</string>",
        encoding="utf-8",
    )
    (launch_agents / "com.ethan.flowmory.harvest.plist").write_text(
        "<string>/Users/example/Library/Application Support/"
        "flowmory-runtime/flowmory</string>",
        encoding="utf-8",
    )

    residue = health._stale_test_launch_agents(home=tmp_path)

    assert residue == (str(stale),)
