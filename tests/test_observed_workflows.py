"""Automatic observed workflows are source projections, not inferred policy."""

import json

from flowmory import structured_candidates
from flowmory.memory_federation import compile_federated_memory
from flowmory.unified_view import unified_status


def source(index=0, **extra):
    return dict(event_id=f"workflow-{index}", project_id="project-a", tool="codex",
                event_type="bugfix", task="Edit source and verify", task_id="task-a",
                timestamp=f"2026-10-14T01:00:0{index}+00:00",
                decisions=["Require backup before activation"], changes=["Edit source"],
                verification=["Synthetic unit check passed"], risks=["Host readback unverified"],
                open_questions=["Does a fresh host load this release?"], **extra)


def records(events):
    assert hasattr(structured_candidates, "build_workflow_records")
    return structured_candidates.build_workflow_records(events)


def test_routine_records_are_automatic_keep_categories_and_do_not_invent_steps():
    events = [source(i) for i in range(3)]
    before = json.dumps(events, sort_keys=True)
    rows = records(events)
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "observed"
    assert row["evidence_ids"] == ["workflow-0", "workflow-1", "workflow-2"]
    assert row["decisions"] == ["Require backup before activation"]
    assert row["changes"] == ["Edit source"]
    assert row["risks"] == ["Host readback unverified"]
    assert row["open_questions"] == ["Does a fresh host load this release?"]
    assert row["steps"] == []
    assert records(list(reversed(events))) == rows
    assert json.dumps(events, sort_keys=True) == before


def test_explicit_order_and_duplicate_evidence_preserved_without_count_inflation():
    event = source(steps=["Inspect source", "Edit source", "Run checks"])
    rows = records([event, event])
    assert rows[0]["steps"] == event["steps"]
    assert rows[0]["evidence_ids"] == [event["event_id"]]


def test_independent_projects_and_tasks_do_not_merge():
    first = source()
    second = source(1)
    second["project_id"] = "project-b"
    third = source(2)
    third["task_id"] = "task-b"
    assert len(records([first, second, third])) == 3


def test_explicit_order_disagreement_preserves_variants_without_new_order():
    first = source(steps=["Inspect", "Edit", "Check"])
    second = source(1, steps=["Inspect", "Check", "Edit"])
    row = records([first, second])[0]
    assert row["steps"] == []
    assert len(row["step_variants"]) == 2
    assert set(row["evidence_ids"]) == {"workflow-0", "workflow-1"}


def test_regular_publication_includes_observed_records_without_acceptance(tmp_path):
    folder = tmp_path / "raw/events/processed/2026-10-14"
    folder.mkdir(parents=True)
    event = source(steps=["Inspect", "Edit", "Check"])
    path = folder / "event.json"
    original = json.dumps(event).encode()
    path.write_bytes(original)
    compile_federated_memory(tmp_path)
    result = unified_status(tmp_path)
    assert len(result["workflow"]["records"]) == 1
    row = result["workflow"]["records"][0]
    assert row["evidence_ids"] == [event["event_id"]]
    assert row["steps"] == event["steps"]
    assert path.read_bytes() == original
    assert not (tmp_path / "state/candidates").exists()
    assert not (tmp_path / "state/analysis").exists()


def test_candidates_do_not_present_unordered_fields_as_steps():
    candidate = structured_candidates.build_workflow_candidates([source(i) for i in range(3)])[0]
    assert candidate.steps == ()


def test_secret_in_explicit_steps_never_reaches_published_records(tmp_path):
    folder = tmp_path / "raw/events/processed/2026-10-14"
    folder.mkdir(parents=True)
    event = source(steps=["api_key=syntheticPrivate12345"])
    (folder / "source.json").write_text(json.dumps(event))
    compile_federated_memory(tmp_path)
    assert "syntheticPrivate12345" not in json.dumps(unified_status(tmp_path))


def test_withdrawn_source_is_removed_from_grouped_record_immediately(tmp_path):
    folder = tmp_path / "raw/events/processed/2026-10-14"
    folder.mkdir(parents=True)
    for index in range(2):
        event = source(index)
        if index:
            event["decisions"] = ["WITHDRAWN source fact"]
        (folder / f"event{index}.json").write_text(json.dumps(event))
    compile_federated_memory(tmp_path)
    (folder / "event1.json").unlink()
    status = unified_status(tmp_path)
    assert "WITHDRAWN" not in json.dumps(status)
    assert status["workflow"]["records"][0]["evidence_ids"] == ["workflow-0"]


def test_duplicate_event_id_does_not_admit_foreign_unpublished_source(tmp_path):
    folder = tmp_path / "raw/events/processed/2026-10-14"
    folder.mkdir(parents=True)
    (folder / "a.json").write_text(json.dumps(source()))
    compile_federated_memory(tmp_path)
    foreign = source()
    foreign.update(owner_id="foreign-owner", project_id="foreign-project",
                   decisions=["FOREIGN PRIVATE SOURCE"])
    (folder / "z.json").write_text(json.dumps(foreign))
    status = unified_status(tmp_path)
    assert "FOREIGN PRIVATE SOURCE" not in json.dumps(status)
    assert "foreign-project" not in json.dumps(status)
    assert status["workflow"]["records"][0]["project_id"] == "project-a"


def test_same_owner_duplicate_event_id_is_ambiguous(tmp_path):
    folder = tmp_path / "raw/events/processed/2026-10-14"
    folder.mkdir(parents=True)
    (folder / "a.json").write_text(json.dumps(source()))
    compile_federated_memory(tmp_path)
    duplicate = source()
    duplicate["verification"] = ["different same-owner source"]
    (folder / "z.json").write_text(json.dumps(duplicate))

    status = unified_status(tmp_path)

    assert status["workflow"]["records"] == []


def test_missing_task_and_session_ids_do_not_invent_one_shared_task():
    first, second = source(), source(1)
    for event in (first, second):
        event.pop("task_id")
    assert len(records([first, second])) == 2


def test_published_task_is_withheld_when_source_content_changes(tmp_path):
    from flowmory.memory_federation import load_published_memory
    folder = tmp_path / "raw/events/processed"
    folder.mkdir(parents=True)
    event = source()
    path = folder / "source.json"
    path.write_text(json.dumps(event))
    compile_federated_memory(tmp_path)
    assert any(c.get("kind") == "workflow_record" for c in load_published_memory(tmp_path)["claims"])
    event["verification"] = ["FAIL: source content changed"]
    path.write_text(json.dumps(event))
    assert not any(c.get("kind") == "workflow_record" for c in load_published_memory(tmp_path)["claims"])
