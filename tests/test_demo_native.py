"""Native profile generation tests, without authenticating or running hosts."""

import json
import shlex
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

from flowmory.demo_native import prepare_demo


@pytest.fixture
def native_base():
    with tempfile.TemporaryDirectory(prefix="flowmory-native-preparation-test-", dir="/private/tmp") as directory:
        base = Path(directory)
        python = base / "installed runtime/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        yield base, python


def generated_files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_native_profiles_use_explicit_runtime_and_one_isolated_root(native_base):
    base, python = native_base
    manifest = prepare_demo(base / "runs", runtime_python=python)
    root = Path(manifest["data_root"])
    project = Path(manifest["project_path"])
    assert manifest["status"] == "prepared" and manifest["host_verified"] is False
    assert manifest["project_id"].startswith("adhoc-")
    assert sorted(path.name for path in project.iterdir()) == ["README.md", "calculator.py", "test_calculator.py"]
    demo = json.loads(Path(manifest["paths"]["demo_config"]).read_text())
    assert demo["demo"] is True and demo["project_path"] == str(project)
    assert demo["allowed_binding_roots"] == [str(project), manifest["home"]]
    hooks = json.loads(Path(manifest["paths"]["codex_hooks"]).read_text())["hooks"]
    assert set(hooks) == {"SessionStart", "UserPromptSubmit", "Stop", "SessionEnd"}
    for event, groups in hooks.items():
        command = shlex.split(groups[0]["hooks"][0]["command"])
        assert command[:4] == [str(python), "-I", "-m", "adapters.hooks.codex_native"]
        assert command[command.index("--root") + 1] == str(root)
        assert command[command.index("--phase") + 1] == event
    claude = json.loads(Path(manifest["paths"]["claude_settings"]).read_text())
    assert set(claude["hooks"]) == {"SessionStart", "Stop"}
    for groups in claude["hooks"].values():
        command = groups[0]["hooks"][0]["command"]
        assert shlex.quote(str(python)) + " -I -m adapters.hooks.claude_code_" in command
        assert "FLOWMORY_ROOT=" + shlex.quote(str(root)) in command
        assert '"${FLOWMORY_ANALYSIS_JOB:-0}"' in command
    assert manifest["env"]["CODEX_HOME"] == manifest["codex_home"]
    assert manifest["env"]["CLAUDE_CONFIG_DIR"] == manifest["claude_config_dir"]


def test_preparation_does_not_copy_credentials_or_write_host_trust(native_base, monkeypatch):
    base, python = native_base
    personal = base / "personal-home"
    for name in (".codex/auth.json", ".codex/config.toml", ".claude/.credentials.json"):
        path = personal / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("DO_NOT_COPY_PERSONAL_TEST_MARKER")
    monkeypatch.setattr(Path, "home", lambda: personal)
    before = generated_files(personal)
    manifest = prepare_demo(base / "runs", runtime_python=python)
    generated = generated_files(Path(manifest["run_dir"]))
    assert generated_files(personal) == before
    assert all(b"DO_NOT_COPY_PERSONAL_TEST_MARKER" not in body for body in generated.values())
    assert not any("auth.json" in path or "credentials" in path for path in generated)
    config = tomllib.loads(Path(manifest["paths"]["codex_config"]).read_text())
    assert config == {"features": {"hooks": True}}
    claude = json.loads(Path(manifest["paths"]["claude_settings"]).read_text())
    assert "permissions" not in claude and "bypassPermissions" not in str(claude)


def test_repeated_preparation_preserves_prior_run_and_quotes_model(native_base):
    base, python = native_base
    first = prepare_demo(base / "runs", runtime_python=python)
    before = generated_files(Path(first["run_dir"]))
    second = prepare_demo(base / "runs", runtime_python=python, model='a-model-with-"quotes"')
    assert first["run_dir"] != second["run_dir"]
    assert first["data_root"] != second["data_root"]
    assert first["instance_id"] != second["instance_id"]
    assert generated_files(Path(first["run_dir"])) == before
    config = tomllib.loads(Path(second["paths"]["codex_config"]).read_text())
    assert config["model"] == 'a-model-with-"quotes"'


def test_preparation_rejects_non_temporary_root_and_missing_runtime(native_base):
    base, _ = native_base
    with pytest.raises(ValueError, match="under /private/tmp"):
        prepare_demo(Path("/Users/unapproved-path"), runtime_python=Path(sys.executable))
    runs = base / "runs"
    with pytest.raises(ValueError, match="explicit executable"):
        prepare_demo(runs, runtime_python=base / "missing-runtime")
    assert not runs.exists()



def test_fresh_demo_has_its_own_verified_fictional_contract_without_personal_reads(native_base, monkeypatch):
    from flowmory.behavior_contract import load
    from flowmory.demo_native import DEMO_CONTRACT

    base, python = native_base
    personal = base / "personal-home"
    personal.mkdir()
    personal_contract = personal / "GLOBAL.md"
    personal_contract.write_text("PERSONAL_CONTRACT_MUST_NOT_BE_READ_OR_COPIED")
    monkeypatch.setattr(Path, "home", lambda: personal)
    monkeypatch.setenv("FLOWMORY_GLOBAL_PATH", str(personal_contract))
    original_read_bytes, original_read_text = Path.read_bytes, Path.read_text
    def guarded_bytes(path, *args, **kwargs):
        assert not path.is_relative_to(personal), "Preparation read a personal contract or file"
        return original_read_bytes(path, *args, **kwargs)
    def guarded_text(path, *args, **kwargs):
        assert not path.is_relative_to(personal), "Preparation read a personal contract or file"
        return original_read_text(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_bytes", guarded_bytes)
    monkeypatch.setattr(Path, "read_text", guarded_text)
    manifest = prepare_demo(base / "runs", runtime_python=python)
    root = Path(manifest["data_root"])
    contract_path = root / "GLOBAL.md"
    assert manifest["paths"]["demo_contract"] == str(contract_path)
    assert contract_path.read_text() == DEMO_CONTRACT
    # The returned native environment pins contract routing to this new demo.
    monkeypatch.setenv("FLOWMORY_GLOBAL_PATH", manifest["env"]["FLOWMORY_GLOBAL_PATH"])
    contract = load(root)
    assert contract.status == "verified"
    assert contract.version == "demo-1"
    assert "fictional sample_project" in contract.text
    assert "unverified reports" in contract.text
    assert "PERSONAL_CONTRACT_MUST_NOT_BE_READ_OR_COPIED" not in contract.text
    assert contract.path == str(contract_path)
