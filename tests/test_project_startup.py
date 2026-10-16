import pytest
from flowmory.harvest import resolve_data_root

def test_explicit_root_takes_precedence(tmp_path):
    explicit = tmp_path / "custom_data"
    explicit.mkdir()
    assert resolve_data_root(explicit) == explicit.resolve()

def test_flowmory_root_env_precedence(tmp_path, monkeypatch):
    custom_root = tmp_path / "flowmory_root_env"
    custom_root.mkdir()
    monkeypatch.setenv("FLOWMORY_ROOT", str(custom_root))
    monkeypatch.delenv("FLOWMORY_DATA_DIR", raising=False)
    assert resolve_data_root() == custom_root.resolve()

def test_conflicting_legacy_env_fails(tmp_path, monkeypatch):
    dir1 = tmp_path / "dir1"
    dir2 = tmp_path / "dir2"
    dir1.mkdir()
    dir2.mkdir()
    monkeypatch.setenv("FLOWMORY_ROOT", str(dir1))
    monkeypatch.setenv("FLOWMORY_DATA_DIR", str(dir2))
    with pytest.raises(ValueError, match="Conflicting environment variables"):
        resolve_data_root()

def test_legacy_flowmory_data_dir_compatibility(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy_dir"
    legacy.mkdir()
    monkeypatch.delenv("FLOWMORY_ROOT", raising=False)
    monkeypatch.setenv("FLOWMORY_DATA_DIR", str(legacy))
    assert resolve_data_root() == legacy.resolve()
