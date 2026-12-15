"""Inert compatibility templates and retired native hook/plugin installers.

All installation and low-level native writers reject with E_HOST_WRITE_RETIRED.
Template rendering is a technical preview; it does not prove native delivery,
change host configuration or make hooks part of passive collection.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class HookInstall:
    tool: str
    config_path: Path
    detail: str


def _claude_hook_template(root: Path, *, home: Path) -> dict:
    runtime_python = home / "Library" / "Application Support" / "flowmory-runtime" / "app" / "venv" / "bin" / "python"
    prefix = f"FLOWMORY_ROOT={shlex.quote(str(root))} {shlex.quote(str(runtime_python))} -I -m"
    prefix = f'[ "${{FLOWMORY_ANALYSIS_JOB:-0}}" = 1 ] || {prefix}'
    return {
        "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": f"{prefix} adapters.hooks.claude_code_session_start", "timeout": 15}]}],
        "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": f"{prefix} adapters.hooks.claude_code_stop", "timeout": 15}]}],
    }


KIRO_STEERING = """---
title: Flowmory inbound hook
type: steering
---

Kiro has no verified public session-lifecycle hook contract in this package.
The steering file is an instruction pointer; the session and steering
observers collect bounded metadata without reading chat content.

Do not invent or enable a Kiro hook setting unless a future host probe proves
the exact public schema.
"""


MINIMAX_SHELL_HOOK = """#!/usr/bin/env zsh
# Generated compatibility helper. Flowmory organizes local evidence without models.
flowmory-minimax-chat() {
  printf '%s\\n' "disabled_by_policy: Flowmory does not call models" >&2
  return 2
}
"""


def _opencode_plugin(_root: Path) -> str:
    """Read the same plugin source in a wheel and a development checkout."""
    from importlib.resources import files

    packaged = files("flowmory.resources").joinpath("opencode", "flowmory.ts")
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8")
    source = Path(__file__).resolve().parents[1] / "integrations" / "opencode" / "flowmory.ts"
    return source.read_text(encoding="utf-8")


def _safe_replace(path: Path, body: str | bytes) -> bool:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def _write_json(path: Path, body: dict) -> bool:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def _retired_install(home: Path, *, root: Path | None = None) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


install_claude_code = _retired_install
install_codex = _retired_install
install_cursor = _retired_install
install_gemini_cli = _retired_install
install_antigravity = _retired_install
install_minimax = _retired_install


def _retired_home_install(home: Path) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


install_kiro = _retired_home_install
install_trae = _retired_home_install


def install_opencode(home: Path, *, root: Path) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_ide_hooks(
    home: Path,
    *,
    root: Path | None = None,
    tools: tuple[str, ...] = (
        "claude-code",
        "codex",
        "cursor",
        "kiro",
        "opencode",
        "trae",
        "minimax",
        "gemini-cli",
        "antigravity",
    ),
) -> list[HookInstall]:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


__all__ = [
    "HookInstall",
    "install_claude_code",
    "install_codex",
    "install_cursor",
    "install_antigravity",
    "install_gemini_cli",
    "install_ide_hooks",
    "install_kiro",
    "install_minimax",
    "install_opencode",
    "install_trae",
]
