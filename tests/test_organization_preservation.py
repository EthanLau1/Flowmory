"""Meaning preservation, independent of presentation budgets."""

import json

import pytest

from flowmory.project_memory import classify_event, event_entry


def event(**extra):
    return dict(event_id="quality-preservation", tool="codex", project_id="project-a",
                event_type="decision", task="Preserve the original decision",
                timestamp="2026-10-14T01:00:00+00:00", **extra)


@pytest.mark.parametrize("field", ["decisions", "changes", "verification", "risks", "open_questions"])
def test_full_durable_fields_keep_tail_restrictions_and_all_items(field):
    values = ["Synthetic source detail " * 60 + " DO NOT DELETE DATA; backups are required."]
    values += [f"Independent fact {i}" for i in range(10)]
    source = event(**{field: values})
    before = json.dumps(source, sort_keys=True)
    _, entry = event_entry(source, evidence_path="raw/events/processed/source.json")
    assert "DO NOT DELETE DATA; backups are required." in entry.text
    assert "Independent fact 9" in entry.text
    assert entry.evidence_path == "raw/events/processed/source.json"
    assert json.dumps(source, sort_keys=True) == before


def test_verification_keeps_the_condition_and_open_question():
    source = event(decisions=["Only the simulated environment passed"],
                   verification=["Unit tests passed"], open_questions=["Real-device readback is unverified"])
    source["event_type"] = "verification"
    _, entry = event_entry(source)
    assert "Only the simulated environment passed" in entry.text
    assert "Real-device readback is unverified" in entry.text


def test_privacy_admission_checks_tail_and_items_beyond_preview_budget():
    source = event(decisions=["safe source " * 50 + " api_key=syntheticcredentialvalue123"])
    assert classify_event(source).durability == "rejected"
    source["decisions"] = ["A safe observation"] * 9 + ["api_key=syntheticcredentialvalue123"]
    assert classify_event(source).durability == "rejected"


def test_native_stop_preserves_long_fact_before_handoff_projection(tmp_path):
    from flowmory import lifecycle
    project = tmp_path / "project"
    project.mkdir()
    statement = "Synthetic bounded output " * 80 + " FAILED: final checks did not pass"
    lifecycle.stop(tmp_path, tool="codex", project_path=project, session_id="quality-native",
                   handoff_summary={"objective": "Capture output", "current_state": "Unverified",
                                    "verifications": [statement]})
    events = [json.loads(p.read_text()) for p in (tmp_path / "raw/events").rglob("*.json")]
    work = [e for e in events if "structured-summary" in e.get("tags", [])]
    assert work
    assert any(statement in e.get("verification", []) for e in work)


def test_complete_safe_source_survives_real_ingest_and_publication(tmp_path):
    from flowmory import ingest, lifecycle
    from flowmory.memory_federation import compile_federated_memory, load_published_memory
    project = tmp_path / "project"
    project.mkdir()
    statement = "Synthetic safe source detail " * 1000 + " DO NOT DELETE DATA"
    lifecycle.stop(tmp_path, tool="codex", project_path=project, session_id="large-source",
                   handoff_summary={"objective": "Preserve complete source", "current_state": "Unverified",
                                    "decisions": [statement]})
    ingest.run(tmp_path, auto_promote=False)
    compile_federated_memory(tmp_path)
    published = load_published_memory(tmp_path)
    assert any(" ".join(statement.split()) in c["statement"] for c in published["claims"])
    sources = [json.loads(p.read_text()) for p in (tmp_path / "raw/events/processed").rglob("*.json")]
    assert any(statement in e.get("decisions", []) for e in sources)
