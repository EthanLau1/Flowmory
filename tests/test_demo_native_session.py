"""Validate native argv/profile boundaries without running authenticated hosts."""

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

from flowmory.demo_native import prepare_demo

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/demo-native-session.py"
SPEC = importlib.util.spec_from_file_location("demo_native_session", SCRIPT)
session = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(session)


@pytest.fixture
def manifest():
    with tempfile.TemporaryDirectory(prefix="flowmory-native-session-unit-", dir="/private/tmp") as directory:
        data = prepare_demo(Path(directory), runtime_python=Path(sys.executable))
        path = Path(data["run_dir"]) / "manifest.json"
        path.write_text(json.dumps(data))
        yield path, data


def fake_native(monkeypatch, code=0):
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        kwargs["stdout"].write('{"synthetic_unit_check":true}\n')
        return subprocess.CompletedProcess(command, code)
    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_codex_keeps_config_and_uses_native_workspace_mode(manifest, monkeypatch):
    path, data = manifest
    config = Path(data["codex_home"]) / "config.toml"
    config.write_text(config.read_text() + '\n[unrelated]\nkeep = "unchanged"\n')
    original = config.read_text()
    monkeypatch.setenv("SYNTHETIC_MODEL_ACCESS", "inherited-only-not-written")
    for key in ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TASK_ID",
                "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_CI", "FLOWMORY_ANALYSIS_JOB"):
        monkeypatch.setenv(key, "nested-parent")
    calls = fake_native(monkeypatch, code=1)
    first = session.run_session(path, "codex")
    assert first["exit_code"] == 1  # Process failure is preserved, never task success.
    command, kwargs = calls[0]
    assert command[:6] == ["codex", "exec", "--enable", "hooks", "--approve-for-me", "--skip-git-repo-check"]
    assert "--sandbox" not in command and not any("bypass" in arg for arg in command)
    assert kwargs["cwd"] == data["project_path"]
    assert kwargs["env"]["SYNTHETIC_MODEL_ACCESS"] == "inherited-only-not-written"
    assert kwargs["env"]["FLOWMORY_GLOBAL_PATH"] == data["paths"]["demo_contract"]
    assert not any(kwargs["env"].get(key) for key in ("CLAUDECODE", "CODEX_THREAD_ID", "FLOWMORY_ANALYSIS_JOB", "CODEX_CI"))
    assert config.read_text().startswith(original)
    assert tomllib.loads(config.read_text())["mcp_servers"]["demo_executor"] == session.executor_config(data)
    after = config.read_text()
    second = session.run_session(path, "codex")
    assert first["job_dir"] != second["job_dir"] and config.read_text() == after
    assert Path(first["output_log"]).stat().st_mode & 0o777 == 0o600
    assert not any((Path(data["run_dir"]) / name).exists() for name in ("auth.json", "credentials.json"))


def test_claude_limits_mcp_tools_and_preserves_settings(manifest, monkeypatch):
    path, data = manifest
    settings = Path(data["claude_config_dir"]) / "settings.json"
    before = settings.read_bytes()
    calls = fake_native(monkeypatch)
    result = session.run_session(path, "claude-code")
    command, kwargs = calls[0]
    assert command[:2] == ["claude", "-p"]
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--setting-sources") + 1] == ""
    assert command[command.index("--allowedTools") + 1].split(",") == session.MCP_TOOLS
    assert command[command.index("--permission-mode") + 1] == "acceptEdits"
    assert "--strict-mcp-config" in command and "bypassPermissions" not in command
    mcp = json.loads(Path(command[command.index("--mcp-config") + 1]).read_text())
    assert mcp == {"mcpServers": {"demo_executor": session.executor_config(data)}}
    assert settings.read_bytes() == before
    assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == data["claude_config_dir"]
    assert result["session_id"] == command[command.index("--session-id") + 1]
    assert result["final_output"] is None


def test_second_tool_prompt_contains_no_first_reference():
    first = session.fixed_prompt("codex")
    reference = re.search(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", first)[0]
    second = session.fixed_prompt("claude-code")
    assert reference not in second
    assert "native startup" in second and "unified release_id" in second
    assert "generators and Decimal" in second and "ordinary-list and empty-list" in second
    assert "active handoff task_id" in second and "never invent a new task_id" in second
    assert all(key in second for key in ("consumed_reference", "consumed_release", "consumed_source_tool"))
    assert re.search(r"demo-codex-sum-[a-f0-9]{8}", first)[0] not in second


def test_claude_can_start_the_app_handoff_without_codex_cli():
    prompt = session.fixed_prompt("claude-code", stage="start")
    assert "demo-claude-sum-" in prompt and "Implement sum_values" in prompt
    assert "incoming native context" not in prompt
    assert "handoff_reference=" in prompt
    assert "from calculator import sum_values" in prompt
    assert "define/reimplement sum_values in tests" in prompt
    assert "actual calculator.py implementation" in prompt


@pytest.mark.parametrize("mutation", ["project", "environment", "demo", "contract"])
def test_manifest_mismatch_fails_before_native_process(manifest, monkeypatch, mutation):
    path, data = manifest
    if mutation == "project":
        data["project_path"] = str(Path(data["run_dir"]) / "other-project")
    elif mutation == "environment":
        data["env"]["CODEX_HOME"] = "/Users/non-demo/.codex"
    elif mutation == "demo":
        config = Path(data["data_root"]) / "state/demo-config.json"
        config.write_text(json.dumps({"demo": False}))
    else:
        contract = Path(data["paths"]["demo_contract"])
        contract.unlink()
        contract.symlink_to(Path(data["project_path"]) / "README.md")
    path.write_text(json.dumps(data))
    calls = fake_native(monkeypatch)
    with pytest.raises(ValueError):
        session.run_session(path, "codex")
    assert calls == [] and not (Path(data["run_dir"]) / "evidence").exists()


def test_conflicting_mcp_configuration_is_not_overwritten(manifest):
    _, data = manifest
    config = Path(data["codex_home"]) / "config.toml"
    config.write_text(config.read_text() + '\n[mcp_servers.demo_executor]\ncommand = "unrelated"\nargs = []\n')
    before = config.read_bytes()
    with pytest.raises(ValueError, match="conflicts"):
        session.configure_codex(data)
    assert config.read_bytes() == before


def test_failed_handoff_verification_preserves_successful_native_process_status(manifest, monkeypatch):
    path, _ = manifest
    fake_native(monkeypatch, code=0)  # Only the subprocess boundary is fictional.
    result = session.run_session(path, "claude-code", stage="start")
    assert result["process_exit_code"] == 0
    assert result["exit_code"] != 0 and result["verification_error"]
    assert "successful native result" in result["verification_error"]
