"""Project-id derivation tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from flowmory.project_id import (
    ProjectIdResolution,
    ensure_project_id,
    load_approved_project_map,
    load_project_map,
    record_project,
    resolve_project_id,
    save_approved_project_map,
    save_project_map,
)


def test_resolve_offline_path(tmp_path: Path) -> None:
    res = resolve_project_id(tmp_path)
    assert res.kind in {"local", "adhoc"}
    assert res.project_id.startswith(("local-", "adhoc-"))


def test_resolve_git_repo(tmp_path: Path) -> None:
    if not _git_available():
        pytest.skip("git not available")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin",
         "https://example.com/me/proj.git"],
        check=True,
    )
    res = resolve_project_id(tmp_path)
    assert res.kind == "git"
    assert res.project_id.startswith("git-")


def test_record_and_cache(tmp_path: Path) -> None:
    target = tmp_path / "wiki"
    target.mkdir()
    res = record_project(target, "/Users/me/projA")
    assert res.project_id.startswith(("local-", "adhoc-"))
    again = record_project(target, "/Users/me/projA")
    assert again.project_id == res.project_id
    cache = load_project_map(target)
    assert "/Users/me/projA" in cache
    save_project_map(target, cache)


def test_recorded_mapping_remains_authoritative_when_git_identity_changes(tmp_path, monkeypatch):
    root = tmp_path / "wiki"
    root.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    key = str(project.resolve())
    save_approved_project_map(root, {key: "approved-project-id"})
    monkeypatch.setattr(
        "flowmory.project_id.resolve_project_id",
        lambda _path: ProjectIdResolution("changed-remote-id", "git", remote="new/repo"),
    )

    result = record_project(root, project)

    assert result.project_id == "approved-project-id"
    assert key not in load_project_map(root)


def test_approved_project_mapping_canonicalizes_conflicting_explicit_id(tmp_path):
    root = tmp_path / "wiki"
    root.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    key = str(project.resolve())
    save_approved_project_map(root, {key: "approved-project-id"})

    payload = {"project_path": str(project), "project_id": "caller-id"}
    ensure_project_id(root, payload)

    assert payload["project_id"] == "approved-project-id"
    assert load_project_map(root).get(key) is None
    assert load_approved_project_map(root)[key] == "approved-project-id"


def test_hub_writer_prefers_approved_id_over_explicit_stale_id(tmp_path):
    from flowmory.hub_service import record_event

    root = tmp_path / "data"
    root.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    key = str(project.resolve())
    save_approved_project_map(root, {key: "restored-source-id"})

    result = record_event(root, {
        "tool": "codex",
        "project_path": str(project),
        "project_id": "stale-host-id",
        "event_type": "verification",
        "task": "synthetic restored identity check",
        "verification": ["approved project identity applied"],
        "importance": "project",
        "privacy": "sanitized",
    })

    assert result["event"]["project_id"] == "restored-source-id"
    assert result["event"]["project_path"] == key
    stored = json.loads(Path(result["absolute_path"]).read_text(encoding="utf-8"))
    assert stored["project_id"] == "restored-source-id"


def test_context_and_registry_prefer_approved_id_over_stale_cache(tmp_path):
    from flowmory import registry
    from flowmory.context import _resolve_id_for_context

    root = tmp_path / "data"
    root.mkdir()
    project = tmp_path / "restored-project"
    project.mkdir()
    key = str(project.resolve())
    save_project_map(root, {key: "stale-cache-id"})
    save_approved_project_map(root, {key: "restored-source-id"})

    assert _resolve_id_for_context(root, key) == "restored-source-id"
    registered = registry.register(root, project)
    assert registered["project_id"] == "restored-source-id"
    assert set(registry.load(root)) == {"restored-source-id"}


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False
