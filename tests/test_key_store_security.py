"""Keychain boundary checks use disposable in-memory credentials only."""
import base64
import hashlib
import json
import os
import sys
import types

import pytest

from flowmory import key_store

SYSTEM_KEYRING = key_store._system_keyring


class MemoryKeychain:
    def __init__(self):
        self.passwords = {}
        self.write_error = False
        self.read_error = False
        self.wrong_readback = False

    def get_password(self, service, account):
        if self.read_error:
            raise RuntimeError("synthetic Keychain locked")
        if self.wrong_readback and (service, account) in self.passwords:
            return base64.b64encode(b"w" * 32).decode("ascii")
        return self.passwords.get((service, account))

    def set_password(self, service, account, value):
        if self.write_error:
            raise RuntimeError("synthetic Keychain denied")
        self.passwords[service, account] = value


@pytest.fixture
def keychain(monkeypatch):
    backend = MemoryKeychain()
    monkeypatch.setattr(key_store, "_system_keyring", lambda: backend, raising=False)
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    return backend


def legacy_key(root, root_key=b"r" * 32, *, additional=False):
    vault_id = "vlt_" + hashlib.sha256(root_key).hexdigest()[:12]
    path = root / "state/vaults/.keychain.json"
    path.parent.mkdir(parents=True)
    data = {vault_id: base64.b64encode(root_key).decode("ascii")}
    if additional:
        data["another-vault"] = base64.b64encode(b"s" * 32).decode("ascii")
    path.write_text(json.dumps(data))
    return path, vault_id, root_key


def test_create_uses_keychain_without_a_local_key_file(tmp_path, keychain):
    vault = key_store.create_vault(tmp_path)
    stored = keychain.passwords[key_store.SERVICE_NAME, vault["vault_id"]]
    assert base64.b64decode(stored) == key_store.decode_recovery_code(vault["recovery_code"])
    assert not (tmp_path / "state/vaults/.keychain.json").exists()


def test_failed_keychain_write_does_not_create_vault_or_fallback(tmp_path, keychain):
    keychain.write_error = True
    with pytest.raises(RuntimeError, match="Keychain"):
        key_store.create_vault(tmp_path)
    assert not (tmp_path / "state/vaults").exists()
    assert not key_store._SESSION_KEYS


def test_keychain_readback_must_match_the_saved_key(tmp_path, keychain):
    keychain.wrong_readback = True
    with pytest.raises(RuntimeError, match="Keychain"):
        key_store.create_vault(tmp_path)
    assert not (tmp_path / "state/vaults").exists()


@pytest.mark.parametrize("stored", ["not-base64!", base64.b64encode(b"x" * 31).decode(),
                                     base64.b64encode(b"x" * 33).decode()])
def test_invalid_keychain_key_is_rejected(tmp_path, keychain, stored):
    keychain.passwords[key_store.SERVICE_NAME, "vlt_example"] = stored
    with pytest.raises(RuntimeError, match="Invalid stored"):
        key_store.unlock_vault(tmp_path, "vlt_example")
    assert not key_store._SESSION_KEYS


def test_legacy_key_migrates_only_after_keychain_readback(tmp_path, keychain):
    path, vault_id, root_key = legacy_key(tmp_path, additional=True)
    unlocked = key_store.unlock_vault(tmp_path, vault_id)
    assert key_store.get_root_key(unlocked["key_handle"]) == root_key
    assert base64.b64decode(keychain.passwords[key_store.SERVICE_NAME, vault_id]) == root_key
    assert json.loads(path.read_text()) == {
        "another-vault": base64.b64encode(b"s" * 32).decode("ascii")}
    assert path.stat().st_mode & 0o777 == 0o600


def test_failed_migration_preserves_the_legacy_key(tmp_path, keychain):
    path, vault_id, _ = legacy_key(tmp_path)
    original = path.read_bytes()
    keychain.write_error = True
    with pytest.raises(RuntimeError, match="Keychain"):
        key_store.unlock_vault(tmp_path, vault_id)
    assert path.read_bytes() == original
    assert not key_store._SESSION_KEYS


def test_conflicting_keychain_entry_preserves_legacy_key(tmp_path, keychain):
    path, vault_id, _ = legacy_key(tmp_path)
    original = path.read_bytes()
    keychain.passwords[key_store.SERVICE_NAME, vault_id] = base64.b64encode(b"q" * 32).decode()
    with pytest.raises(RuntimeError, match="conflict"):
        key_store.unlock_vault(tmp_path, vault_id)
    assert path.read_bytes() == original
    assert not key_store._SESSION_KEYS


def test_interrupted_legacy_cleanup_can_be_retried(tmp_path, keychain, monkeypatch):
    path, vault_id, root_key = legacy_key(tmp_path)
    original = path.read_bytes()
    replace = os.replace

    def interrupted(*args):
        raise OSError("synthetic interrupted cleanup")

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(RuntimeError, match="migration"):
        key_store.unlock_vault(tmp_path, vault_id)
    assert path.read_bytes() == original
    assert base64.b64decode(keychain.passwords[key_store.SERVICE_NAME, vault_id]) == root_key
    assert not key_store._SESSION_KEYS
    monkeypatch.setattr(os, "replace", replace)
    unlocked = key_store.unlock_vault(tmp_path, vault_id)
    assert key_store.get_root_key(unlocked["key_handle"]) == root_key
    assert json.loads(path.read_text()) == {}


def test_symlinked_legacy_key_file_is_not_read_or_modified(tmp_path, keychain):
    target, vault_id, _ = legacy_key(tmp_path / "outside")
    original = target.read_bytes()
    link = tmp_path / "inside/state/vaults/.keychain.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    with pytest.raises(RuntimeError, match="Unsafe legacy"):
        key_store.unlock_vault(tmp_path / "inside", vault_id)
    assert target.read_bytes() == original
    assert not keychain.passwords


def test_missing_keyring_fails_closed_without_local_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(key_store, "_system_keyring", SYSTEM_KEYRING)
    for name in ("keyring", "keyring.backends", "keyring.backends.macOS"):
        monkeypatch.setitem(sys.modules, name, None)
    with pytest.raises(RuntimeError, match="Keychain"):
        key_store.create_vault(tmp_path)
    assert not (tmp_path / "state/vaults").exists()


@pytest.mark.parametrize("failure", ["read_error", "write_error"])
def test_explicit_recovery_code_allows_only_a_reported_ephemeral_session(
    tmp_path, keychain, failure
):
    setattr(keychain, failure, True)
    root_key = b"r" * 32
    vault_id = "vlt_" + hashlib.sha256(root_key).hexdigest()[:12]
    unlocked = key_store.unlock_vault(
        tmp_path, vault_id, recovery_code=key_store.encode_recovery_code(root_key))
    assert unlocked["key_storage"] == "session-only"
    assert "recovery code" in unlocked["storage_warning"]
    assert key_store.get_root_key(unlocked["key_handle"]) == root_key
    assert not (tmp_path / "state/vaults/.keychain.json").exists()
    assert not keychain.passwords
    key_store.lock_vault(unlocked["key_handle"])
    with pytest.raises((RuntimeError, ValueError)):
        key_store.unlock_vault(tmp_path, vault_id)


def test_native_backend_does_not_use_a_configured_plaintext_plugin(monkeypatch):
    backend = MemoryKeychain()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyrings.alt.file.PlaintextKeyring")
    for name in ("keyring", "keyring.backends", "keyring.backends.macOS"):
        module = types.ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules["keyring.backends.macOS"].Keyring = lambda: backend
    assert SYSTEM_KEYRING() is backend


def test_unsupported_system_cannot_create_an_unprotected_vault(tmp_path, monkeypatch):
    monkeypatch.setattr(key_store, "_system_keyring", SYSTEM_KEYRING)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(key_store.KeyStorageUnavailable, match="Keychain"):
        key_store.create_vault(tmp_path)
    assert not (tmp_path / "state/vaults").exists()


@pytest.mark.parametrize("content", ["invalid-json", "[]", '{"vlt_example": "invalid!"}'])
def test_invalid_legacy_file_is_retained(tmp_path, keychain, content):
    path = tmp_path / "state/vaults/.keychain.json"
    path.parent.mkdir(parents=True)
    path.write_text(content)
    with pytest.raises(key_store.KeyStorageError):
        key_store.unlock_vault(tmp_path, "vlt_example")
    assert path.read_text() == content
    assert not keychain.passwords
    assert not key_store._SESSION_KEYS


def test_ephemeral_recovery_still_checks_existing_backup_decryption(tmp_path, keychain):
    from flowmory import backup

    keychain.read_error = True
    root_key = b"r" * 32
    vault_id = "vlt_" + hashlib.sha256(root_key).hexdigest()[:12]
    directory = tmp_path / "state/vault/backups"
    directory.mkdir(parents=True)
    package, _ = backup.encrypt_format3(
        b"synthetic content", b"different-key".ljust(32, b"x"),
        vault_id=vault_id, snapshot_id="synthetic")
    (directory / "synthetic.flowmory3").write_bytes(package)
    with pytest.raises(ValueError, match="cannot decrypt"):
        key_store.unlock_vault(
            tmp_path, vault_id, recovery_code=key_store.encode_recovery_code(root_key))
    assert not key_store._SESSION_KEYS
    assert not (tmp_path / "state/vaults/.keychain.json").exists()


def test_backend_exception_does_not_expose_key_bytes(tmp_path, keychain, monkeypatch):
    sensitive_text = "synthetic-key-material-must-not-appear"

    def fail(*args):
        raise RuntimeError(sensitive_text)

    monkeypatch.setattr(keychain, "set_password", fail)
    with pytest.raises(key_store.KeyStorageUnavailable) as error:
        key_store.create_vault(tmp_path)
    assert sensitive_text not in str(error.value)
    assert error.value.__suppress_context__
