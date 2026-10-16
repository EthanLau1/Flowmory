from __future__ import annotations

import pytest

from flowmory import gateway, memory_api, webauth
from flowmory.project_id import record_project


def test_recall_api_requires_session(tmp_path):
    with pytest.raises(gateway.ApiError) as raised:
        gateway.handle_api(tmp_path, "POST", "/api/memory/recall", body={"question": "synthetic query"})

    assert raised.value.status.value == 401


def test_recall_api_uses_local_evidence_recall_and_preserves_scope(tmp_path, monkeypatch):
    calls = []
    packet = {"scope": "project", "hits": [{"fact_id": "synthetic-event"}]}

    monkeypatch.setattr(webauth, "handle_me", lambda *args, **kwargs: {"wallet": "synthetic-owner", "kind": "local"})

    def recall(root, question, *, project_path=None, limit=6, mode="compact"):
        calls.append((root, question, project_path, limit, mode))
        return packet

    monkeypatch.setattr(memory_api, "recall", recall)
    result = gateway.handle_api(
        tmp_path,
        "POST",
        "/api/memory/recall",
        body={
            "question": "synthetic task verification",
            "project_path": "/synthetic/project",
            "limit": 4,
            "mode": "deep",
        },
        auth_header="Bearer synthetic-session",
    )

    assert result == packet
    assert calls == [(tmp_path, "synthetic task verification", "/synthetic/project", 4, "deep")]


def test_recall_result_keeps_task_session_and_event_provenance(tmp_path, monkeypatch):
    project = tmp_path / "synthetic-project"
    project.mkdir()
    project_id = record_project(tmp_path, project).project_id
    event_dir = tmp_path / "raw/events/processed/2026-10-16"
    event_dir.mkdir(parents=True)
    (event_dir / "synthetic-event.json").write_text(
        '{"event_id":"synthetic-event","timestamp":"2026-10-16T09:00:00+08:00",'
        '"tool":"codex","project_id":"' + project_id + '","project_path":"' + str(project) + '",'
        '"event_type":"decision","importance":"project","privacy":"sanitized",'
        '"task":"verify deterministic search","task_id":"task-synthetic",'
        '"session_id":"session-synthetic","decisions":["keep source traceability"]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(webauth, "handle_me", lambda *args, **kwargs: {"wallet": "synthetic-owner", "kind": "local"})

    result = gateway.handle_api(
        tmp_path,
        "POST",
        "/api/memory/recall",
        body={"question": "source traceability", "project_path": str(project)},
        auth_header="Bearer synthetic-session",
    )

    assert result["scope"] == "project"
    assert result["project_id"] == project_id
    assert result["hits"][0]["fact_id"] == "synthetic-event"
    assert result["hits"][0]["task_id"] == "task-synthetic"
    assert result["hits"][0]["session_id"] == "session-synthetic"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"question": "  "},
        {"question": "x" * 2001},
        {"question": "valid", "limit": 0},
        {"question": "valid", "limit": 21},
        {"question": "valid", "mode": "model"},
        {"question": "valid", "project_path": 7},
    ],
)
def test_recall_api_rejects_invalid_queries_without_calling_recall(tmp_path, monkeypatch, body):
    monkeypatch.setattr(webauth, "handle_me", lambda *args, **kwargs: {"wallet": "synthetic-owner", "kind": "local"})
    monkeypatch.setattr(memory_api, "recall", lambda *args, **kwargs: pytest.fail("recall must not run"))

    with pytest.raises(ValueError):
        gateway.handle_api(
            tmp_path,
            "POST",
            "/api/memory/recall",
            body=body,
            auth_header="Bearer synthetic-session",
        )
