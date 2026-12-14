"""Prepare an inert Flowmory runtime and fictional project, without native profiles."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from importlib.resources import files
from typing import Any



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
    """Prepare the real isolated product; never configure or launch native tools."""
    base_dir = Path(base_dir).expanduser().resolve()
    if not base_dir.is_relative_to(Path("/private/tmp")):
        raise ValueError("Product demo runs must stay under /private/tmp")
    runtime_python = Path(os.path.abspath(Path(runtime_python).expanduser()))
    if not runtime_python.is_file() or not os.access(runtime_python, os.X_OK):
        raise ValueError("An explicit executable installed runtime Python is required")
    calculator = files("flowmory.resources").joinpath("calculator.py")
    if not calculator.is_file():
        raise ValueError("The fictional sample calculator project is unavailable")
    base_dir.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="flowmory-product-", dir=base_dir))
    project, root, home = run / "sample_project", run / "data", run / "empty-source-home"
    for path in (project, root, home):
        path.mkdir()
    (project / "calculator.py").write_bytes(calculator.read_bytes())
    (project / "README.md").write_text(
        "# Sample calculator\n\nThis fictional project is isolated from your own workspaces.\n",
        encoding="utf-8",
    )
    contract = root / "GLOBAL.md"
    contract.write_text(DEMO_CONTRACT, encoding="utf-8")
    config = {"demo": True, "instance_id": run.name, "project_path": str(project),
              "home": str(home), "allowed_binding_roots": [str(project)]}
    config_path = root / "state/demo-config.json"
    _write_json(config_path, config)
    from flowmory.demo_workflow import runtime_status
    from flowmory.user_scope import ensure_user_scope
    ensure_user_scope(root, create=True)
    status = runtime_status(root)
    return {"run_dir": str(run), "data_root": str(root), "project_path": str(project),
            "home": str(home), "runtime_python": str(runtime_python), "instance_id": run.name,
            "project_id": status["project"]["id"], "owner_id": status["owner_id"],
            "data_root_id": status["data_root_id"],
            "paths": {"demo_contract": str(contract), "demo_config": str(config_path)},
            "status": "prepared", "host_verified": False,
            "native_channel_status": "channel_unavailable",
            "instructions": ["Use the Flowmory frontend and backend with this fictional runtime.",
                             "Native automatic reading remains unverified; no host configuration is installed."]}
