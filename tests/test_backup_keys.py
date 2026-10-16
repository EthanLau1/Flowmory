import pytest

from flowmory import key_store
from tests.test_key_store_security import MemoryKeychain


@pytest.fixture(autouse=True)
def isolated_keychain(monkeypatch):
    backend = MemoryKeychain()
    monkeypatch.setattr(key_store, "_system_keyring", lambda: backend)
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    return backend

def test_recovery_code_entropy_and_checksum(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    
    vault = key_store.create_vault(root)
    assert vault["vault_id"].startswith("vlt_")
    assert vault["recovery_code"].startswith("LWM1-")
    assert vault["recovery_verified"] is False
    
    raw_R = key_store.decode_recovery_code(vault["recovery_code"])
    assert len(raw_R) == 32
    
    # Checksum failure on tampering
    tampered = vault["recovery_code"][:-1] + ("A" if vault["recovery_code"][-1] != "A" else "B")
    with pytest.raises(ValueError, match="Recovery code checksum mismatch"):
        key_store.decode_recovery_code(tampered)

def test_verify_recovery(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    
    vault = key_store.create_vault(root)
    res = key_store.verify_recovery(root, vault["vault_id"], vault["recovery_code"])
    assert res["recovery_verified"] is True
    
    status = key_store.get_vault_status(root, vault["vault_id"])
    assert status["recovery_verified"] is True

def test_unlock_and_lock_vault(tmp_path):
    root = tmp_path / "data_root"
    root.mkdir()
    
    vault = key_store.create_vault(root)
    unlocked = key_store.unlock_vault(root, vault["vault_id"])
    assert "key_handle" in unlocked
    
    R = key_store.get_root_key(unlocked["key_handle"])
    assert len(R) == 32
    
    key_store.lock_vault(unlocked["key_handle"])
    with pytest.raises(ValueError, match="Invalid or expired key handle"):
        key_store.get_root_key(unlocked["key_handle"])

def test_fresh_environment_unlock_with_recovery_code(tmp_path, isolated_keychain):
    root1 = tmp_path / "env1"
    root1.mkdir()
    vault = key_store.create_vault(root1)
    
    # Environment 2: clean empty directory without local key storage
    root2 = tmp_path / "env2"
    root2.mkdir()
    isolated_keychain.passwords.clear()  # Simulate a different machine's empty OS Keychain.
    
    # Unlocking without recovery code fails
    with pytest.raises(ValueError, match="Cannot unlock vault"):
        key_store.unlock_vault(root2, vault["vault_id"])
        
    # Unlocking with recovery code succeeds
    unlocked2 = key_store.unlock_vault(root2, vault["vault_id"], recovery_code=vault["recovery_code"])
    R2 = key_store.get_root_key(unlocked2["key_handle"])
    assert R2 == key_store.decode_recovery_code(vault["recovery_code"])
