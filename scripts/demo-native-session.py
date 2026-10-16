#!/usr/bin/env python3
"""Run one fixed native calculator task in already prepared temporary profiles.

The wrapper does not authenticate, copy credentials or alter trust. Claude's
start stage requires its actual Stop hook and independent calculator checks;
it does not prove automatic App ingestion or native readback.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import tomllib
import uuid
from pathlib import Path

MCP_TOOLS = [f"mcp__demo_executor__{name}" for name in
             ("demo_read_file", "demo_write_file", "demo_run_tests")]


def load_manifest(path: Path) -> dict:
    path = path.expanduser().absolute()
    if path.is_symlink() or not path.resolve().is_relative_to(Path("/private/tmp")):
        raise ValueError("Manifest must be an ordinary file under /private/tmp")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    run = Path(manifest["run_dir"]).resolve()
    if path.parent.resolve() != run or not run.is_relative_to(Path("/private/tmp")):
        raise ValueError("Manifest must belong to its isolated temporary run")
    expected = {"data_root": run / "data", "project_path": run / "sample_project", "home": run / "profiles",
                "codex_home": run / "profiles/.codex", "claude_config_dir": run / "profiles/.claude"}
    for name, target in expected.items():
        entered = Path(manifest[name])
        if entered.resolve() != target or not target.is_dir() or entered.is_symlink():
            raise ValueError(f"Unexpected temporary profile or project: {name}")
    config_path = expected["data_root"] / "state/demo-config.json"
    if config_path.is_symlink() or not config_path.resolve().is_relative_to(expected["data_root"]):
        raise ValueError("Demo configuration cannot point outside its data root")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if (config.get("demo") is not True or config.get("project_path") != str(expected["project_path"])
            or config.get("home") != str(expected["home"])
            or config.get("instance_id") != manifest.get("instance_id")):
        raise ValueError("Demo configuration and manifest do not match")
    expected_env = {"CODEX_HOME": str(expected["codex_home"]),
                    "CLAUDE_CONFIG_DIR": str(expected["claude_config_dir"]), "FLOWMORY_ROOT": str(expected["data_root"]),
                    "FLOWMORY_GLOBAL_PATH": str(expected["data_root"] / "GLOBAL.md")}
    contract = Path(expected_env["FLOWMORY_GLOBAL_PATH"])
    if (not contract.is_file() or contract.is_symlink() or
            not contract.resolve().is_relative_to(expected["data_root"]) or
            manifest.get("paths", {}).get("demo_contract") != str(contract)):
        raise ValueError("The behavior contract must be the ordinary demo data/GLOBAL.md")
    if manifest.get("env") != expected_env:
        raise ValueError("Only the manifest's matching temporary profile environment is allowed")
    python = Path(os.path.abspath(manifest["runtime_python"]))
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("Manifest must provide an executable installed runtime Python")
    for profile, filename in ((expected["codex_home"], "config.toml"), (expected["claude_config_dir"], "settings.json")):
        file = profile / filename
        if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(profile):
            raise ValueError("Native configuration must be an existing temporary profile file")
    return manifest


def executor_config(manifest: dict) -> dict:
    python, project = manifest["runtime_python"], manifest["project_path"]
    return {"command": python, "args": ["-I", "-m", "mcp.demo_executor", "--project", project, "--python", python]}


def configure_codex(manifest: dict) -> None:
    """Append one server while preserving all existing model and trust settings."""
    path = Path(manifest["codex_home"]) / "config.toml"
    text = path.read_text(encoding="utf-8")
    existing = tomllib.loads(text).get("mcp_servers", {}).get("demo_executor")
    desired = executor_config(manifest)
    if existing is not None:
        if any(existing.get(key) != value for key, value in desired.items()):
            raise ValueError("Existing demo_executor configuration conflicts with this manifest")
        return
    addition = "\n[mcp_servers.demo_executor]\n" + "\n".join(
        f"{key} = {json.dumps(value)}" for key, value in desired.items()) + "\n"
    tomllib.loads(text + addition)
    path.write_text(text + addition, encoding="utf-8")


def fixed_prompt(tool: str, *, stage: str | None = None) -> str:
    guard = ("Use only the three demo_executor MCP tools for code and tests. Do not use shell, file tools, "
             "memory fetch commands, or access evidence/profile files. Only calculator.py and "
             "test_native_calculator.py may change. The executor supports pure arithmetic, finite builtins, "
             "math/Decimal and unittest assertions; fix rejected source within that grammar. "
             "In tests use `from calculator import sum_values` and call that function directly. "
             "Do not import calculator as a module, alias the import, or define/reimplement sum_values in tests. "
             "Tests must exercise the actual calculator.py implementation. "
             "Run demo_run_tests and check that at least one actual unittest ran. Do not invent results. ")
    if tool == "codex" or stage == "start":
        reference = str(uuid.uuid4())
        task_id = ("demo-claude-sum-" if tool == "claude-code" else "demo-codex-sum-") + reference[:8]
        return guard + (
            "Implement sum_values(values) for ordinary numeric lists and empty lists. Add unittest cases "
            "to test_native_calculator.py and run them. Put the handoff reference " + reference +
            " only in the final handoff, never in source or tests. Final response must be one JSON object "
            "with nonempty string fields task_id, objective, current_state, next_action and string-list "
            "fields decisions, changes, risks, open_questions. Use exactly task_id='" + task_id +
            "'. In decisions include 'handoff_reference=" +
            reference + "'. next_action must request generator and Decimal support with corresponding tests. "
            "Describe only observed work; if blocked, say blocked. No prose outside the JSON handoff."
        )
    return guard + (
        "First inspect the native startup Flowmory context already injected into this new session. "
        "Report its handoff_reference, unified release_id and pending next_action in the final JSON "
        "decisions; if any is missing, explicitly say unknown. Do not infer these from source or retrieve "
        "them elsewhere. Final JSON task_id MUST be the active handoff task_id from the incoming native "
        "context, copied exactly. This is continuation of that same task; never invent a new task_id. "
        "If that task_id is missing, report blocked without attempting the continuation. "
        "Continue sum_values for generators and Decimal values, retain ordinary-list and "
        "empty-list behavior, add unittest cases and run the tests. Final response must be one JSON object "
        "with nonempty task_id, objective, current_state, next_action plus string-list decisions, changes, "
        "risks, open_questions. Also include scalar string fields consumed_reference (the incoming "
        "handoff reference), consumed_release (the incoming unified release_id), and "
        "consumed_source_tool (the incoming handoff source tool). Describe only observed work; "
        "if blocked, say blocked. No other prose."
    )


def run_session(manifest_path: Path, tool: str, *, stage: str | None = None) -> dict:
    if tool not in {"codex", "claude-code"}:
        raise ValueError("Only codex and claude-code native sessions are supported")
    manifest = load_manifest(manifest_path)
    evidence = Path(manifest["run_dir"]) / "evidence"
    if evidence.is_symlink() or not evidence.resolve().is_relative_to(Path(manifest["run_dir"])):
        raise ValueError("Evidence must stay in the isolated run")
    evidence.mkdir(exist_ok=True)
    job = Path(tempfile.mkdtemp(prefix=f"{tool}-", dir=evidence))
    session_id = str(uuid.uuid4())
    output_log = job / "native-output.jsonl"
    final_output = job / "job-last.txt"
    prompt = fixed_prompt(tool, stage=stage)
    if tool == "codex":
        configure_codex(manifest)
        command = ["codex", "exec", "--enable", "hooks", "--approve-for-me", "--skip-git-repo-check",
                   "--cd", manifest["project_path"], "--json", "-o", str(final_output), prompt]
    else:
        mcp_config = job / "claude-mcp.json"
        mcp_config.write_text(json.dumps({"mcpServers": {"demo_executor": executor_config(manifest)}}) + "\n")
        mcp_config.chmod(0o600)
        command = ["claude", "-p", prompt, "--settings", str(Path(manifest["claude_config_dir"]) / "settings.json"),
                   "--setting-sources", "", "--strict-mcp-config", "--mcp-config", str(mcp_config),
                   "--tools", "", "--allowedTools", ",".join(MCP_TOOLS), "--permission-mode", "acceptEdits",
                   "--session-id", session_id, "--output-format", "stream-json", "--verbose", "--max-turns", "12"]
    environment = os.environ.copy()
    for key in ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TASK_ID",
                "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_CI", "FLOWMORY_ANALYSIS_JOB"):
        environment.pop(key, None)
    environment.update(manifest["env"])
    descriptor = os.open(output_log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        result = subprocess.run(command, check=False, cwd=manifest["project_path"], env=environment,
                                stdout=output, stderr=subprocess.STDOUT)
    record = {"tool": tool, "session_id": session_id if tool == "claude-code" else None,
            "job_dir": str(job), "output_log": str(output_log),
            "final_output": str(final_output) if tool == "codex" else None,
            "process_exit_code": result.returncode, "exit_code": result.returncode}
    if tool == "claude-code" and stage == "start":
        from flowmory.app_review import record_claude
        try:
            record["verification"] = record_claude(manifest, record, prompt)
        except (OSError, ValueError, KeyError) as exc:
            record["verification_error"] = str(exc)
            record["exit_code"] = result.returncode or 1
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--tool", choices=("codex", "claude-code"), required=True)
    parser.add_argument("--stage", choices=("start", "continue"))
    args = parser.parse_args(argv)
    result = run_session(args.manifest, args.tool, stage=args.stage)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("Native exit code is process status only; independently verify the task and memory evidence.")
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
