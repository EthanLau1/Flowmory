"""Regression checks for deterministic recall and independent fact scoring."""
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from flowmory.evidence import build_evidence_item
from flowmory.eval import EvalCase, _evaluate_recall_case
from flowmory.project_id import ProjectIdResolution
from flowmory.recall import _matches_question, build_recall_packet


@pytest.mark.parametrize("query", ["zebraquantumxyz", "", "?!"])
def test_recall_empty_match_is_explicitly_insufficient(tmp_path: Path, query: str):
    path = tmp_path / "raw/events/processed/e.json"
    path.parent.mkdir(parents=True)
    body = json.dumps({"event_id": "e", "project_id": "p", "task": "Offline backup supported"})
    path.write_text(body)
    with patch("flowmory.recall.record_project", return_value=ProjectIdResolution("p", "local")):
        packet = build_recall_packet(tmp_path, query, project_path=str(tmp_path))
    assert packet.evidence == ()
    assert packet.coverage == "insufficient"
    assert path.read_text() == body


@pytest.mark.parametrize("query, actual, match", [
    ("API_KEY", "Environment variable API_KEY is required", True),
    ("API_KEY", "Environment variable APIKEY is required", False),
    ("restore_path", "The restorepath setting holds the directory", False),
    ("api", "The api module is available", True),
    ("api", "The APIKEY variable is available", False),
    ("离线备份", "离线备份保留原始内容和来源", True),
])
def test_recall_preserves_identifier_boundaries(query, actual, match):
    assert _matches_question(build_evidence_item({"statement": actual}), query) is match


@pytest.mark.parametrize("expected, actual, passed", [
    ("Remote backup enabled", "Remote backup enabled: no", False),
    ("Retry count: 3", "Retry count: 30", False),
    ("Delete cache", "Do not delete cache", False),
    ("Publish after approval", "Publish after approval only if tests pass", False),
    ("API_KEY required", "APIKEY required", False),
    ("Remote backup enabled: no", "Remote backup enabled: no", True),
    ("Source retained", "Task summary; Source retained; Test passed", True),
    ("来源保留", "任务摘要；来源保留；验证完成", True),
])
def test_fact_score_requires_complete_fact_or_explicit_clause(tmp_path, expected, actual, passed):
    packet = build_recall_packet(tmp_path, "query")
    item = build_evidence_item({"statement": actual, "source_paths": ["raw/right.json"]})
    result = _evaluate_recall_case(
        EvalCase("query", "unused", expected_fact=expected, expected_source="raw/right.json"),
        replace(packet, evidence=(item,)),
    )
    assert result.passed is passed


def test_verification_score_cannot_accept_failure_suffix(tmp_path):
    packet = build_recall_packet(tmp_path, "query")
    item = build_evidence_item({"statement": "backup", "verification": ["device pass: no"]})
    result = _evaluate_recall_case(
        EvalCase("query", "unused", expected_fact="backup", expected_verification="device pass"),
        replace(packet, evidence=(item,)),
    )
    assert not result.passed


@pytest.mark.parametrize("expected, actual, passed", [
    ("Source directory: /Data", "Source directory: /data", False),
    ("Environment variable API_KEY is required", "Environment variable api_key is required", False),
    ("Source directory: /Data", "SOURCE DIRECTORY: /Data", True),
    ("Backup enabled", "BACKUP ENABLED", True),
    ("Delete originals", "Delete originals; only if approved", False),
    ("Delete originals", "Delete originals; unless backup failed", False),
    ("删除原始内容", "删除原始内容；仅在用户授权后", False),
    ("删除原始内容", "删除原始内容；除非备份失败", False),
    ("删除原始内容", "删除原始内容；只有验证完成才执行", False),
    ("Delete originals; only if approved", "Delete originals; only if approved", True),
    ("Delete originals", "Task summary; Delete originals; Verification complete", True),
])
def test_scoring_preserves_technical_case_and_trailing_qualifications(tmp_path, expected, actual, passed):
    packet = build_recall_packet(tmp_path, "query")
    result = _evaluate_recall_case(
        EvalCase("query", "unused", expected_fact=expected),
        replace(packet, evidence=(build_evidence_item({"statement": actual}),)),
    )
    assert result.passed is passed


@pytest.mark.parametrize("query, actual, match", [
    ("API_KEY", "Environment variable api_key is required", False),
    ("/Data", "Source directory /data is available", False),
    ("/Data", "Source directory /Data is available", True),
    ("backup", "BACKUP is supported", True),
])
def test_technical_query_case_is_preserved(query, actual, match):
    assert _matches_question(build_evidence_item({"statement": actual}), query) is match
