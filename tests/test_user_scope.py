"""Synthetic data roots must never be shared between trusted user identities."""

import json
from http import HTTPStatus

import pytest

from flowmory import context, gateway
from flowmory.user_scope import SCOPE_PATH, ensure_user_scope


def test_read_only_legacy_root_does_not_create_user_state(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWMORY_USER_ID", "example-user-a")
    assert ensure_user_scope(tmp_path) == "example-user-a"
    assert list(tmp_path.iterdir()) == []


def test_two_users_have_separate_roots_and_cannot_rebind(tmp_path, monkeypatch):
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    assert ensure_user_scope(root_a, owner_id="example-user-a", create=True) == "example-user-a"
    assert ensure_user_scope(root_b, owner_id="example-user-b", create=True) == "example-user-b"
    with pytest.raises(ValueError, match="different user"):
        ensure_user_scope(root_a, owner_id="example-user-b", create=True)
    monkeypatch.setenv("FLOWMORY_USER_ID", "example-user-b")
    with pytest.raises(gateway.ApiError) as error:
        gateway.handle_api(root_a, "GET", "/api/unified/status", {"owner_id": ["example-user-a"]})
    assert error.value.status == HTTPStatus.FORBIDDEN
    with pytest.raises(ValueError, match="different user"):
        context.build(root_a, tool="example-cli", project_path=None)
    assert gateway.handle_api(root_b, "GET", "/api/unified/status")["available"] is False


def test_corrupt_or_redirected_owner_marker_fails_closed(tmp_path):
    marker = tmp_path / SCOPE_PATH
    marker.parent.mkdir()
    marker.write_text("invalid json")
    with pytest.raises(ValueError, match="unreadable"):
        ensure_user_scope(tmp_path)
    marker.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"owner_id": "example-user"}))
    marker.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        ensure_user_scope(tmp_path)


def test_publication_from_other_user_is_not_returned(tmp_path, monkeypatch):
    from flowmory.memory_federation import compile_federated_memory, load_published_memory

    monkeypatch.setenv("FLOWMORY_USER_ID", "example-user-a")
    compile_federated_memory(tmp_path)
    monkeypatch.setenv("FLOWMORY_USER_ID", "example-user-b")
    with pytest.raises(ValueError):
        load_published_memory(tmp_path)
    with pytest.raises(ValueError):
        compile_federated_memory(tmp_path)
