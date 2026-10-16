"""Prepare fresh native profiles and a fictional project, without host state.

Preparation is not a host test. Authentication and native trust decisions are
left to the caller and the hosts; no personal configuration is copied here.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Any

from flowmory.adapters import _write_codex_hooks
from flowmory.demo_workflow import runtime_status
from flowmory.harvest import runtime_paths
from flowmory.hooks_gen import _claude_hook_template
from flowmory.project_id import resolve_project_id
from flowmory.user_scope import ensure_user_scope


DEMO_CONTRACT = """<!-- contract-version: demo-1 -->
# Fictional Flowmory demonstration contract

- Project work is limited to this isolated run's fictional sample_project.
- Native host instructions, permissions, authentication and trust remain authoritative.
- Preparation must not change authentication or native trust decisions.
- Do not read, copy or import personal memories, configuration, credentials or host logs.
- Assistant reports and proposed actions remain unverified reports, not verified facts.
- Generated configuration, context previews and callback receipts do not prove task completion or actual context use.
- Preserve uncertainty; verification requires actual task results and independent native readback evidence.
"""


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def prepare_demo(
    base_dir: Path,
    *,
    runtime_python: Path,
    model: str | None = None,
) -> dict[str, Any]:
    """Create one fresh run; callers may configure bounded permissions later."""
    base_dir = Path(base_dir).expanduser().resolve()
    if not base_dir.is_relative_to(Path("/private/tmp")):
        raise ValueError("Native demo runs must stay under /private/tmp")
    # Preserve the venv entrypoint: resolving its python symlink would silently
    # replace the installed runtime with the underlying system interpreter.
    runtime_python = Path(os.path.abspath(Path(runtime_python).expanduser()))
    if not runtime_python.is_file() or not os.access(runtime_python, os.X_OK):
        raise ValueError("An explicit executable installed runtime Python is required")
    source = Path(__file__).resolve().parent.parent / "examples/sample_project"
    if not all((source / name).is_file() for name in ("README.md", "calculator.py", "test_calculator.py")):
        raise ValueError("The fictional sample calculator project is unavailable")
    base_dir.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="flowmory-native-", dir=base_dir))
    project, root, home = run / "sample_project", run / "data", run / "profiles"
    project.mkdir()
    for name in ("README.md", "calculator.py", "test_calculator.py"):
        shutil.copyfile(source / name, project / name)
    root.mkdir()
    contract_path = root / "GLOBAL.md"
    contract_path.write_text(DEMO_CONTRACT, encoding="utf-8")
    codex_home, claude_home = home / ".codex", home / ".claude"
    codex_home.mkdir(parents=True)
    claude_home.mkdir(parents=True)
    instance_id = run.name
    project_id = resolve_project_id(project).project_id
    config = {
        "demo": True, "instance_id": instance_id, "project_path": str(project),
        "home": str(home), "allowed_binding_roots": [str(project), str(home)],
    }
    demo_config = root / "state/demo-config.json"
    _write_json(demo_config, config)
    owner_id = ensure_user_scope(root, create=True)

    codex_hooks = codex_home / "hooks.json"
    _write_codex_hooks(codex_hooks, root, home=home)
    hooks = json.loads(codex_hooks.read_text(encoding="utf-8"))
    for groups in hooks["hooks"].values():
        for group in groups:
            for handler in group["hooks"]:
                command = shlex.split(handler["command"])
                command[0] = str(runtime_python)
                handler["command"] = shlex.join(command)
    _write_json(codex_hooks, hooks)
    codex_config = codex_home / "config.toml"
    config_lines = ([f"model = {json.dumps(model)}", ""] if model else [])
    codex_config.write_text("\n".join([*config_lines, "[features]", "hooks = true", ""]), encoding="utf-8")

    claude_hooks = _claude_hook_template(root, home=home)
    default_python = runtime_paths(root, home=home).app_venv / "bin/python"
    for groups in claude_hooks.values():
        for group in groups:
            for handler in group["hooks"]:
                handler["command"] = handler["command"].replace(
                    shlex.quote(str(default_python)), shlex.quote(str(runtime_python)), 1,
                )
    claude_settings = claude_home / "settings.json"
    _write_json(claude_settings, {"hooks": claude_hooks})
    instructions = [
        "Authenticate only these temporary profiles through the native host flow.",
        "Review the native trust prompt for this fictional project; preparation does not change trust.",
        "Run native sessions from project_path with the returned profile environment.",
        "If permissions are needed, allow only this project and its verification commands.",
        "A generated hook or context preview is not proof of native delivery or completed work.",
    ]
    return {
        "run_dir": str(run), "data_root": str(root), "project_path": str(project),
        "home": str(home), "codex_home": str(codex_home), "claude_config_dir": str(claude_home),
        "runtime_python": str(runtime_python), "instance_id": instance_id,
        "project_id": project_id, "owner_id": owner_id,
        "data_root_id": runtime_status(root)["data_root_id"],
        "paths": {"demo_contract": str(contract_path), "demo_config": str(demo_config), "codex_hooks": str(codex_hooks),
                  "codex_config": str(codex_config), "claude_settings": str(claude_settings)},
        "env": {"CODEX_HOME": str(codex_home), "CLAUDE_CONFIG_DIR": str(claude_home),
                "FLOWMORY_ROOT": str(root), "FLOWMORY_GLOBAL_PATH": str(contract_path)},
        "commands": {"codex": ["codex", "--enable", "hooks", "exec", "--cd", str(project)],
                     "claude": ["claude", "--settings", str(claude_settings)]},
        "instructions": instructions, "status": "prepared", "host_verified": False,
    }
