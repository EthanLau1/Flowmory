"""Negative controls for useful recall and factual scoring, never model judged."""

import json

from flowmory.eval import run_recall_eval
from flowmory.project_id import record_project
from flowmory.recall import build_recall_packet


def workspace(tmp_path):
    root = tmp_path / "root"
    project = tmp_path / "ProjectA"
    root.mkdir()
    project.mkdir()
    pid = record_project(root, project).project_id
    folder = root / "raw/events/processed/2026-10-14"
    folder.mkdir(parents=True)
    source = dict(event_id="backup-decision", tool="codex", project_id=pid,
                  project_path=str(project), event_type="decision", importance="project",
                  privacy="sanitized", timestamp="2026-10-14T01:00:00+00:00",
                  task="Remote backup enabled: no", decisions=["Remote backup remains disabled"])
    (folder / "source.json").write_text(json.dumps(source))
    return root, project, pid


def test_unrelated_question_returns_no_claimed_answer(tmp_path):
    root, project, _ = workspace(tmp_path)
    packet = build_recall_packet(root, "zebraquantumxyz", project_path=str(project))
    assert packet.evidence == ()
    assert packet.coverage == "insufficient"
    assert packet.missing


def test_fact_scoring_does_not_accept_positive_substring_in_negative_statement(tmp_path):
    root, project, pid = workspace(tmp_path)
    suite = root / "suite.txt"
    suite.write_text(f"remote backup|unused|Remote backup enabled|{pid}|complete|false\n")
    assert run_recall_eval(root, suite, project_path=str(project)).pass_count == 0


def test_full_expected_negative_fact_passes_with_source(tmp_path):
    root, project, pid = workspace(tmp_path)
    suite = root / "suite.txt"
    suite.write_text(f"remote backup|unused|Remote backup enabled: no|{pid}|complete|false|raw/events/processed/*/source.json\n")
    assert run_recall_eval(root, suite, project_path=str(project)).pass_count == 1


def test_exact_query_phrase_outranks_partial_overlap(tmp_path):
    root, project, pid = workspace(tmp_path)
    source = root / "raw/events/processed/2026-10-14"
    for index, task in enumerate(("Use API_KEY in fixture", "Use APIKEY in fixture",
                                  "Do not delete original records", "Delete temporary cache")):
        (source / f"lexical-{index}.json").write_text(json.dumps({
            "event_id": f"lexical-{index}", "project_id": pid, "tool": "codex",
            "event_type": "decision", "task": task, "decisions": [task]}))
    for query, expected in (("API_KEY", "lexical-0"), ("do not delete", "lexical-2")):
        packet = build_recall_packet(root, query, project_path=str(project))
        assert [i.fact_id for i in packet.evidence] == [expected]


def test_incomplete_capture_is_useful_but_not_claimed_complete(tmp_path):
    root, project, _ = workspace(tmp_path)
    path = root / "raw/events/processed/2026-10-14/source.json"
    event = json.loads(path.read_text())
    event["open_questions"] = ["Capture incomplete: earlier observations omitted."]
    path.write_text(json.dumps(event))
    packet = build_recall_packet(root, "remote backup", project_path=str(project))
    assert packet.evidence
    assert packet.coverage == "partial"
    assert "complete source capture" in packet.missing


def test_fact_contract_preserves_identifier_case():
    from flowmory.eval import _fact_matches
    assert _fact_matches("Use API_KEY", "Use API_KEY; Keep its source")
    assert not _fact_matches("Use API_KEY", "Use api_key; Keep its source")
