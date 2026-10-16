"""Source-preserving regression cases independent of the quality benchmark."""

from pathlib import Path

import pytest

from flowmory.memory_federation import compile_federated_memory, load_published_memory


def publish(root: Path, *statements: str) -> dict:
    path = root / "raw/tool-snapshots/codex/current/memory.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("scope: global\n" + "".join(f"- {text}\n" for text in statements), encoding="utf-8")
    compile_federated_memory(root)
    return load_published_memory(root)


def test_structured_row_keeps_entity_and_property_in_conflict_identity(tmp_path):
    result = publish(tmp_path, "Feature: backups; Enabled: yes", "Feature: recovery; Enabled: yes")
    assert len(result["claims"]) == 2
    assert result["conflicts"] == []
    result = publish(tmp_path, "Feature: backups; Enabled: yes", "Feature: backups; Enabled: no")
    assert result["claims"] == []
    assert len(result["conflicts"]) == 2


@pytest.mark.parametrize("qualifier", ["when", "if"])
def test_same_attribute_under_different_conditions_is_compatible(tmp_path, qualifier):
    result = publish(tmp_path, f"Backup mode: local {qualifier} offline",
                     f"Backup mode: remote {qualifier} online")
    assert len(result["claims"]) == 2
    assert result["conflicts"] == []
    result = publish(tmp_path, f"Backup mode: local {qualifier} offline",
                     f"Backup mode: remote {qualifier} offline")
    assert len(result["conflicts"]) == 2


@pytest.mark.parametrize("left,right", [
    ("Supported formats: gzip", "Supported formats: zip"),
    ("Permissions: read local files", "Permissions: write derived index"),
    ("Local backup: encryption enabled", "Local backup: checksum enabled"),
])
def test_collection_members_and_independent_flags_are_compatible(tmp_path, left, right):
    result = publish(tmp_path, left, right)
    assert len(result["claims"]) == 2
    assert result["conflicts"] == []


@pytest.mark.parametrize("statement", ["Never push.", "不得上传真实记忆。", "Tests pass.", "模式：离线"])
def test_short_meaningful_statements_survive_with_source(tmp_path, statement):
    result = publish(tmp_path, statement, "!!!", "...")
    assert [row["statement"] for row in result["claims"]] == [statement]
    source = result["claims"][0]["provenance"][0]
    assert source["line"] == 2
    assert source["source_path"].endswith("memory.md")


@pytest.mark.parametrize("left,right", [
    ("Use API_KEY for authentication.", "Use APIKEY for authentication."),
    ("Use API_KEY for authentication.", "Use api_key for authentication."),
    ("Read /Data/Workspace for context.", "Read /data/workspace for context."),
    ("Keep a*b as the expression.", "Keep ab as the expression."),
])
def test_technical_differences_are_not_duplicates(tmp_path, left, right):
    result = publish(tmp_path, left, right)
    assert {row["statement"] for row in result["claims"]} == {left, right}
    assert result["conflicts"] == []


@pytest.mark.parametrize("relation", ["supports", "requires", "stores"])
def test_additive_facts_remain_active(tmp_path, relation):
    facts = (f"Flowmory {relation} offline backup.", f"Flowmory {relation} Chinese interface.")
    result = publish(tmp_path, *facts)
    assert {row["statement"] for row in result["claims"]} == set(facts)
    assert result["conflicts"] == []


@pytest.mark.parametrize("positive,negative", [
    ("Flowmory supports offline backup.", "Flowmory does not support offline backup."),
    ("Flowmory stores raw photos.", "Flowmory does not store raw photos."),
    ("Flowmory stores raw photos.", "Flowmory does NOT store raw photos."),
])
def test_opposite_assertions_remain_visible_conflicts(tmp_path, positive, negative):
    result = publish(tmp_path, positive, negative)
    assert result["claims"] == []
    assert {row["statement"] for row in result["conflicts"]} == {positive, negative}


def test_explicit_attribute_disagreement_still_conflicts(tmp_path):
    facts = ("Login: use signed passwords", "Login: use signed passkeys")
    result = publish(tmp_path, *facts)
    assert result["claims"] == []
    assert {row["statement"] for row in result["conflicts"]} == set(facts)


def test_formatting_duplicates_keep_all_provenance(tmp_path):
    result = publish(tmp_path, "Use **API_KEY** for authentication.", "Use API_KEY for authentication.")
    assert len(result["claims"]) == 1
    assert {row["line"] for row in result["claims"][0]["provenance"]} == {2, 3}
