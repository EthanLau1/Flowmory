"""Synthetic equivalents of generic native turn results; no private transcripts."""
import json
from unittest.mock import patch

import pytest

from flowmory.memory_federation import compile_federated_memory
from flowmory.project_id import ProjectIdResolution
from flowmory.recall import build_recall_packet


def write_event(root, event_id="target", **updates):
    event = {
        "event_id": event_id, "event_type": "verification", "tool": "codex",
        "project_id": "p", "timestamp": "2026-10-14T10:00:00+00:00",
        "session_id": "session", "task_id": "task", "importance": "project",
        "task": "Observed codex turn results", "decisions": [], "changes": [],
        "verification": ["Observed tool output: installed no-model organizer update verified; 已安装后台无模型更新验收完成。"],
        "risks": ["Assistant report (unverified): 原始来源保留；时间归属损失仍未验证。"],
        "open_questions": ["Next step: independently verify fresh-session host readback."],
        **updates,
    }
    path = root / "raw/events/processed" / (event_id + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(event, ensure_ascii=False))
    return path


def recall(root, question):
    with patch("flowmory.recall.record_project", return_value=ProjectIdResolution("p", "local")):
        return build_recall_packet(root, question, project_path=str(root), limit=5)


@pytest.mark.parametrize("query", [
    "无模型", "已安装后台无模型更新 验收", "installed no-model organizer update",
    "原始来源保留 时间归属损失", "fresh-session host readback", "后台无模型更新完成 原始来源保留 下一步",
])
def test_generic_native_summary_retrieves_classified_source(tmp_path, query):
    path = write_event(tmp_path)
    original = path.read_bytes()
    packet = recall(tmp_path, query)
    assert any("target" in row.source_event_ids for row in packet.evidence)
    visible = json.dumps(packet.as_dict(), ensure_ascii=False)
    assert "Observed tool output:" in visible
    assert "Assistant report (unverified):" in visible
    assert "时间归属损失仍未验证" in visible
    assert path.read_bytes() == original


def test_relevant_native_task_wins_over_incidental_keyword(tmp_path):
    write_event(tmp_path)
    for i in range(7):
        write_event(tmp_path, f"a-old-{i}", task="Background interface translation",
                    verification=["Interface translation available"], risks=[], open_questions=[])
    packet = recall(tmp_path, "background installed no-model organizer update")
    assert "target" in packet.evidence[0].source_event_ids


def test_single_incidental_word_does_not_claim_complete(tmp_path):
    write_event(tmp_path, verification=["Installed interface translation"], risks=[], open_questions=[])
    packet = recall(tmp_path, "installed automated encrypted recovery")
    assert packet.coverage == "partial"


def test_short_source_fact_still_complete(tmp_path):
    write_event(tmp_path, verification=["Offline backup supported"], risks=[], open_questions=[])
    assert recall(tmp_path, "offline backup").coverage == "complete"


def test_published_workflow_record_is_recalled_with_original_provenance(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    path = write_event(tmp_path)
    compile_federated_memory(tmp_path)
    packet = recall(tmp_path, "已安装后台无模型更新")
    records = [row for row in packet.evidence if row.fact_type == "workflow_record"]
    assert records
    assert "target" in records[0].source_event_ids
    assert str(path.relative_to(tmp_path)) in records[0].source_paths


def test_published_workflow_record_relocates_by_event_identity_and_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    original = write_event(tmp_path)
    compile_federated_memory(tmp_path)

    relocated = tmp_path / "raw/events/processed/2026-10-14/target.json"
    relocated.parent.mkdir(parents=True)
    original.rename(relocated)

    records = [row for row in recall(tmp_path, "已安装后台无模型更新").evidence
               if row.fact_type == "workflow_record"]
    assert records
    assert records[0].source_paths == (str(relocated.relative_to(tmp_path)),)


def test_duplicate_processed_event_id_makes_historical_workflow_ambiguous(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    original = write_event(tmp_path)
    compile_federated_memory(tmp_path)

    duplicate = tmp_path / "raw/events/processed/archive/target-copy.json"
    duplicate.parent.mkdir(parents=True)
    duplicate.write_bytes(original.read_bytes())

    records = [row for row in recall(tmp_path, "已安装后台无模型更新").evidence
               if row.fact_type == "workflow_record"]
    assert records == []
    assert not any("target" in row.source_event_ids
                   for row in recall(tmp_path, "已安装后台无模型更新").evidence)


def test_duplicate_workflow_provenance_id_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    write_event(tmp_path)
    compile_federated_memory(tmp_path)
    published = json.loads((tmp_path / "state/federation/claims.json").read_text())
    record = next(row for row in published["claims"] if row.get("kind") == "workflow_record")
    record["provenance"].append(dict(record["provenance"][0]))

    from flowmory.evidence import resolve_workflow_record_sources

    assert resolve_workflow_record_sources(
        tmp_path, record, owner_id="synthetic-owner"
    ) is None


def test_relocated_workflow_source_requires_original_content_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    original = write_event(tmp_path)
    compile_federated_memory(tmp_path)

    changed = json.loads(original.read_text())
    changed["verification"] = ["Different source content"]
    relocated = tmp_path / "raw/events/processed/2026-10-14/target.json"
    relocated.parent.mkdir(parents=True)
    relocated.write_text(json.dumps(changed, ensure_ascii=False))
    original.unlink()

    records = [row for row in recall(tmp_path, "已安装后台无模型更新").evidence
               if row.fact_type == "workflow_record"]
    assert records == []


def test_processed_event_symlink_outside_data_root_is_not_admitted(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    root = tmp_path / "data"
    original = write_event(root)
    outside = tmp_path / "outside-event.json"
    outside.write_bytes(original.read_bytes())
    original.unlink()
    original.symlink_to(outside)

    from flowmory.project_memory import load_processed_events

    assert load_processed_events(root) == ()
    packet = recall(root, "已安装后台无模型更新")
    assert packet.evidence == ()


def test_processed_event_directory_symlink_is_not_admitted(tmp_path):
    root = tmp_path / "data"
    external_processed = tmp_path / "external" / "processed"
    external_processed.mkdir(parents=True)
    event_path = external_processed / "event.json"
    event_path.write_text(json.dumps({
        "event_id": "outside-event", "event_type": "verification", "tool": "codex",
        "project_id": "p", "timestamp": "2026-10-14T10:00:00+00:00",
        "task": "external source", "verification": ["outside root"],
    }))
    processed = root / "raw" / "events" / "processed"
    processed.parent.mkdir(parents=True)
    processed.symlink_to(external_processed, target_is_directory=True)

    from flowmory.project_memory import load_processed_events

    assert load_processed_events(root) == ()


@pytest.mark.parametrize("updates", [
    {"status": "withdrawn"}, {"owner_id": "other-owner"},
    {"verification": ["<environment_context> private installation output"]},
    {"verification": ["secret token sk-" + "A" * 30]},
])
def test_recall_reapplies_admission_owner_and_withdrawal(tmp_path, updates):
    write_event(tmp_path, **updates)
    assert not recall(tmp_path, "installation output installed organizer").evidence


def test_withdrawn_source_removes_published_workflow_record(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    path = write_event(tmp_path)
    compile_federated_memory(tmp_path)
    event = json.loads(path.read_text())
    event["status"] = "withdrawn"
    path.write_text(json.dumps(event, ensure_ascii=False))
    assert not recall(tmp_path, "已安装后台无模型更新").evidence


def test_evidence_json_roundtrip_preserves_classifications(tmp_path):
    from flowmory.evidence import EvidenceItem, build_evidence_item
    from flowmory.recall import render_recall_packet

    write_event(tmp_path)
    packet = recall(tmp_path, "无模型")
    source = packet.evidence[0]
    rebuilt = EvidenceItem(**source.as_dict())
    assert rebuilt.retrieval_text == source.retrieval_text
    assert build_evidence_item(source.as_dict()).classified_fields == source.classified_fields
    rendered = render_recall_packet(packet)
    assert "verification: Observed tool output:" in rendered
    assert "risks: Assistant report (unverified):" in rendered


def test_cli_markdown_shows_native_classified_evidence(tmp_path):
    from typer.testing import CliRunner
    from flowmory.cli import app
    from flowmory.project_id import record_project

    project = tmp_path / "project"
    project.mkdir()
    pid = record_project(tmp_path, project).project_id
    write_event(tmp_path, project_id=pid)
    result = CliRunner().invoke(app, ["hub", "recall", "无模型", "--project", str(project),
                                   "--format", "markdown", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "Observed tool output:" in result.output
    assert "Assistant report (unverified):" in result.output


def test_filtered_query_cannot_revive_explicitly_superseded_fact(tmp_path):
    write_event(tmp_path, "old", event_type="decision", task="Original endpoint",
                decisions=["Endpoint alpha"], verification=[], risks=[], open_questions=[],
                fact_key="endpoint")
    write_event(tmp_path, "new", event_type="decision", task="Replacement endpoint",
                decisions=["Endpoint beta"], verification=[], risks=[], open_questions=[],
                fact_key="endpoint", supersedes="old")
    packet = recall(tmp_path, "alpha")
    assert packet.evidence
    assert packet.evidence[0].state == "historical"


def test_workflow_time_uses_actual_instant_across_timezones(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    write_event(tmp_path, "a", timestamp="2026-10-15T00:30:00+08:00")
    write_event(tmp_path, "b", timestamp="2026-10-14T18:30:00Z")
    compile_federated_memory(tmp_path)
    rows = recall(tmp_path, "无模型").evidence
    record = next(item for item in rows if item.fact_type == "workflow_record")
    assert record.observed_at == "2026-10-14T18:30:00Z"


def test_publication_does_not_spend_topk_on_duplicate_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    for i in range(4):
        write_event(tmp_path, f"e{i}", task_id=f"task-{i}",
                    verification=["Offline backup validation completed"], risks=[], open_questions=[])
    before = recall(tmp_path, "offline backup")
    compile_federated_memory(tmp_path)
    after = recall(tmp_path, "offline backup")
    assert {eid for row in before.evidence for eid in row.source_event_ids} == {
        eid for row in after.evidence for eid in row.source_event_ids
    }
    assert len(after.evidence) == 4


def test_published_projection_cannot_revive_superseded_single_source(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    write_event(tmp_path, "old", task_id="old-task", event_type="decision", task="Original endpoint",
                decisions=["Endpoint alpha"], verification=[], risks=[], open_questions=[], fact_key="endpoint")
    write_event(tmp_path, "new", task_id="new-task", event_type="decision", task="Replacement endpoint",
                decisions=["Endpoint beta"], verification=[], risks=[], open_questions=[],
                fact_key="endpoint", supersedes="old")
    compile_federated_memory(tmp_path)
    rows = recall(tmp_path, "alpha").evidence
    assert rows and all(row.state == "historical" for row in rows)


@pytest.mark.parametrize("actual, expected", [
    ("API-KEY configured", True), ("api-key configured", False),
    ("API_KEY configured", False), ("APIKEY configured", False),
])
def test_hyphen_technical_identifier_remains_exact(tmp_path, actual, expected):
    write_event(tmp_path, verification=[actual], risks=[], open_questions=[])
    packet = recall(tmp_path, "API-KEY")
    assert bool(packet.evidence) is expected
    assert (packet.coverage == "complete") is expected


def test_independent_tasks_cannot_pool_terms_into_complete(tmp_path):
    write_event(tmp_path, "a", task_id="installation-task", verification=["Installed update"], risks=[], open_questions=[])
    write_event(tmp_path, "b", task_id="other-task", verification=["No model verification"], risks=[], open_questions=[])
    packet = recall(tmp_path, "installed no-model update")
    assert packet.evidence and packet.coverage == "partial"
    assert {row.task_id for row in packet.evidence} == {"installation-task", "other-task"}
    assert all(row.session_id == "session" for row in packet.evidence)


def test_same_task_can_join_classified_evidence_with_attribution(tmp_path):
    write_event(tmp_path, "a", verification=["Installed update"], risks=[], open_questions=[])
    write_event(tmp_path, "b", verification=["No model verification"], risks=[], open_questions=[])
    packet = recall(tmp_path, "installed no-model update")
    assert packet.coverage == "complete"
    assert all(row.as_dict()["task_id"] == "task" for row in packet.evidence)


def test_multi_source_workflow_cannot_present_superseded_value_as_current(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-owner")
    write_event(tmp_path, "old", event_type="decision", task="Original endpoint",
                decisions=["Endpoint alpha"], verification=[], risks=[], open_questions=[], fact_key="endpoint")
    write_event(tmp_path, "new", event_type="decision", task="Replacement endpoint",
                decisions=["Endpoint beta"], verification=[], risks=[], open_questions=[],
                fact_key="endpoint", supersedes="old")
    compile_federated_memory(tmp_path)
    old = recall(tmp_path, "alpha")
    assert old.evidence and all(row.state == "historical" for row in old.evidence)
    record = next(row for row in old.evidence if row.fact_type == "workflow_record")
    assert set(record.source_event_ids) == {"old", "new"}
    assert "contains_historical_sources" in record.retrieval_reasons
    new = recall(tmp_path, "beta")
    assert any(row.state == "current" and row.source_event_ids == ("new",) for row in new.evidence)
