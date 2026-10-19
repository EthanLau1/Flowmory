"""`flowmory context` tests (acceptance: markdown + json output, all priority sections)."""

from __future__ import annotations

import json
from pathlib import Path

from flowmory import context as flowmory_context
from flowmory import ingest
from flowmory.events import make_event


def _seed_event(root: Path, project_path: Path, **overrides):
    event = make_event(
        tool="claude-code",
        project_path=str(project_path),
        project_id="git-demo",
        event_type="decision",
        task="bootstrap",
        verification=["smoke-ok"],
        decisions=["ship-it"],
    )
    event.update(overrides)
    inbox_dir = root / "raw" / "events" / "inbox" / "2026-07-11"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    (inbox_dir / f"{event['event_id']}.json").write_text(
        json.dumps(event, ensure_ascii=False), encoding="utf-8"
    )


def test_context_markdown_sections(tmp_path: Path) -> None:
    project_path = tmp_path / "proj"
    project_path.mkdir()
    _seed_event(tmp_path, project_path)
    ingest.run(tmp_path, with_lock=False)

    report = flowmory_context.build(
        tmp_path,
        tool="claude-code",
        project_path=str(project_path),
        format="markdown",
        limit=4,
    )
    assert "Global Memory" in report.markdown
    assert "Project Memory" in report.markdown
    assert "Scope: project" in report.markdown
    assert "ship-it" in report.markdown


def test_context_json_mode(tmp_path: Path) -> None:
    project_path = tmp_path / "proj"
    project_path.mkdir()
    report = flowmory_context.build(
        tmp_path,
        tool="codex",
        project_path=str(project_path),
        format="json",
    )
    data = json.loads(report.markdown)
    assert data["tool"] == "codex"
    assert "global_rules" in data
    assert "recent_activity" in data


def test_approved_identity_never_falls_back_to_another_project_page(tmp_path: Path) -> None:
    from flowmory import project_id, project_memory

    project = tmp_path / "restored-project"
    project.mkdir()
    derived_id = project_id.resolve_project_id(project).project_id
    project_id.save_approved_project_map(tmp_path, {str(project): "restored-source-id"})
    unrelated_page = project_memory.project_page_path(tmp_path, derived_id)
    unrelated_page.parent.mkdir(parents=True, exist_ok=True)
    unrelated_page.write_text("# Unapproved project\nDo not expose this other project memory.\n")

    report = flowmory_context.build(tmp_path, tool="codex", project_path=str(project))

    assert report.project_id == "restored-source-id"
    assert report.data["project_id"] == "restored-source-id"
    assert "Do not expose this other project memory" not in report.markdown


def test_context_contains_canonical_behavior_contract(tmp_path: Path) -> None:
    (tmp_path / "GLOBAL.md").write_text(
        "<!-- contract-version: 7 -->\n# Contract\n\nDo the verified thing.\n",
        encoding="utf-8",
    )

    report = flowmory_context.build(
        tmp_path,
        tool="codex",
        project_path=None,
        format="json",
    )
    data = json.loads(report.markdown)

    assert data["behavior_contract"]["version"] == "7"
    assert len(data["behavior_contract"]["sha256"]) == 64
    assert "behavior_contract" in report.markdown


def test_context_recalls_only_accepted_structured_candidates(tmp_path: Path) -> None:
    from flowmory.structured_candidates import build_workflow_candidates, review_candidate, save_candidate

    candidate = build_workflow_candidates(
        [
            {
                "event_id": f"e-{i}",
                "event_type": "verification",
                "tool": "codex",
                "project_id": "p1",
                "task": "run checks",
                "verification": ["checks passed"],
            }
            for i in range(3)
        ]
    )[0]
    save_candidate(tmp_path, candidate)
    processed = tmp_path / "raw" / "events" / "processed" / "2026-07-11"
    processed.mkdir(parents=True)
    for event_id in candidate.evidence_ids:
        (processed / f"{event_id}.json").write_text(
            json.dumps({"event_id": event_id}), encoding="utf-8"
        )
    assert "Accepted Workflows" not in flowmory_context.build(
        tmp_path, tool="codex", project_path=None
    ).markdown
    review_candidate(tmp_path, candidate.candidate_id, decision="accept")
    assert "Accepted Workflows" not in flowmory_context.build(
        tmp_path, tool="codex", project_path=None
    ).markdown


def test_context_recalls_only_accepted_compiler_candidates(tmp_path: Path) -> None:
    from flowmory.memory_compiler import Candidate, review_analysis_candidate, save_candidate

    candidate = Candidate(
        candidate_id="compiler-1",
        kind="workflow",
        claim="The verified release loop recurs across two projects.",
        scope=("p1", "p2"),
        evidence_ids=("e1", "e2"),
        state="analyzed",
    )
    save_candidate(tmp_path, candidate)
    assert "Accepted Compiler Findings" not in flowmory_context.build(
        tmp_path, tool="codex", project_path=None
    ).markdown

    review_analysis_candidate(tmp_path, candidate.candidate_id, decision="accept")
    report = flowmory_context.build(tmp_path, tool="codex", project_path=None)
    assert "Accepted Compiler Findings" not in report.markdown
    assert report.data["accepted_analysis_candidates"] == []


def test_context_only_includes_approved_global_principles(tmp_path: Path) -> None:
    global_dir = tmp_path / "wiki" / "global"
    global_dir.mkdir(parents=True)
    (global_dir / "approved.md").write_text(
        "---\ntitle: Approved\ntype: principle\nstatus: approved\ntags: [principle]\n---\n# Approved\n",
        encoding="utf-8",
    )
    (global_dir / "pattern.md").write_text(
        "---\ntitle: Pattern\ntype: pattern\nstatus: approved\ntags: [pattern]\n---\n# Pattern\n",
        encoding="utf-8",
    )
    (global_dir / "draft.md").write_text(
        "---\ntitle: Draft\ntype: principle\nstatus: review\ntags: [principle]\n---\n# Draft\n",
        encoding="utf-8",
    )
    (global_dir / "recurring-tag-lifecycle-39-projects.md").write_text(
        "---\ntitle: Noise\ntype: principle\nstatus: approved\ntags: [lifecycle]\n---\n# Noise\n",
        encoding="utf-8",
    )

    report = flowmory_context.build(tmp_path, tool="codex", project_path=None, format="json")
    data = json.loads(report.markdown)
    titles = {item["title"] for item in data["global_rules"]}
    assert titles == {"Approved", "Pattern"}



def test_active_handoff_markdown_includes_reported_current_state(tmp_path: Path) -> None:
    from flowmory.handoff import create_handoff
    from flowmory.project_id import record_project

    project = tmp_path / "synthetic-calculator"
    project.mkdir()
    resolution = record_project(tmp_path, project)
    state = "Assistant report (unverified): Reference SAMPLE-7K2; empty input returns zero."
    packet = create_handoff(
        tmp_path, project_id=resolution.project_id, task_id="sample-task",
        source_tool="codex", objective="Add sum_values", current_state=state,
        next_action="Assistant proposal (unverified): Add generator input tests",
    )
    report = flowmory_context.build(tmp_path, tool="claude-code", project_path=str(project))
    active = report.markdown.split("## Active Handoff", 1)[1].split("\n## ", 1)[0]
    assert f"- id: `{packet.handoff_id}`" in active
    assert "- task_id: `sample-task`" in active
    assert "- source: codex" in active
    assert "- objective: Add sum_values" in active
    assert f"- current_state: {state}" in active
    assert "- next_action: Assistant proposal (unverified): Add generator input tests" in active
    assert report.data["active_handoff"]["current_state"] == state



def test_native_preview_prioritizes_release_and_active_handoff_before_long_history(tmp_path: Path, monkeypatch) -> None:
    from flowmory.handoff import create_handoff
    from flowmory.project_id import record_project
    from flowmory.project_memory import project_page_path

    project = tmp_path / "synthetic-project"
    project.mkdir()
    resolution = record_project(tmp_path, project)
    page = project_page_path(tmp_path, resolution.project_id)
    page.parent.mkdir(parents=True)
    history = ("Synthetic earlier decision " + "retained history " * 100).rstrip()
    page.write_text("# Project Memory\n\n## Decisions\n- " + history + "\n")
    state = "Assistant report (unverified): Reference SAMPLE-PREVIEW-4; iterable input is supported."
    next_action = "Assistant proposal (unverified): Add decimal and one-shot-generator tests."
    packet = create_handoff(
        tmp_path, project_id=resolution.project_id, task_id="same-active-task",
        source_tool="codex", objective="Continue the calculator task",
        current_state=state, next_action=next_action,
    )
    release = "synthetic-current-release"
    memory = "Synthetic native memory " + "retained published source " * 130
    monkeypatch.setattr(flowmory_context, "load_published_memory", lambda *args, **kwargs: {
        "release_id": release,
        "claims": [{"statement": memory, "scope": [resolution.project_id],
                    "tool": "codex", "source_label": "synthetic source"}],
        "conflicts": [],
    })
    report = flowmory_context.build(tmp_path, tool="claude-code", project_path=str(project))
    preview = report.markdown[:2048]
    assert f"- release: `{release}`" in preview
    assert f"- id: `{packet.handoff_id}`" in preview
    assert "- task_id: `same-active-task`" in preview
    assert f"- current_state: {state}" in preview
    assert f"- next_action: {next_action}" in preview
    assert report.markdown.index("- release:") < report.markdown.index("## Active Handoff")
    assert report.markdown.index("## Active Handoff") < report.markdown.index("## Behavior Contract")
    assert report.markdown.count("## Active Handoff") == 1
    assert report.markdown.count(f"- release: `{release}`") == 1
    assert memory in report.markdown
    assert history in report.markdown
    assert report.markdown.index(history) > 2048
    assert len(report.markdown) > 2048
