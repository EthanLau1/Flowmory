"""Read historical shell-hook markers without changing native profiles.

The bundled hook and its fingerprint/marker readers remain available for source
inspection. Installation, refresh and removal are retired before any effect;
Flowmory never cleans existing user shell configuration automatically.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import re
from dataclasses import dataclass
from pathlib import Path



MARKER_START = "# FLOWMORY:SHELL-HOOK-START"
MARKER_END = "# FLOWMORY:SHELL-HOOK-END"
_FP_HEADER_RE = re.compile(r"^# FLOWMORY:SHELL-HOOK-FP:\s*([0-9a-f]+)\s*$", re.MULTILINE)

DEFAULT_RC_PATHS: tuple[Path, ...] = (
    Path.home() / ".zshrc",
)


@dataclass(frozen=True)
class InstallResult:
    """Outcome of an install/uninstall attempt."""

    rc_path: Path
    changed: bool
    already_installed: bool
    hook_path: Path | None


def _resolve_rc(rc_path: Path | None) -> Path:
    if rc_path is not None:
        return rc_path.expanduser().resolve()
    for candidate in DEFAULT_RC_PATHS:
        if candidate.exists():
            return candidate.resolve()
    return DEFAULT_RC_PATHS[0].expanduser().resolve()


def _hook_path(flowmory_root: Path) -> Path:
    # A migrated DATA_ROOT may still contain a legacy ``flowmory/`` code mirror.
    # Only a real source checkout (identified by its project manifest) may
    # supply executable code; runtime data must use the installed wheel.
    checkout_hook = (flowmory_root / "flowmory" / "flowmory_shell_hook.zsh").resolve()
    if (flowmory_root / "pyproject.toml").is_file() and checkout_hook.is_file():
        return checkout_hook

    # Installed wheels keep executable code in site-packages while DATA_ROOT
    # contains only mutable state. Use the packaged hook instead of assuming
    # that the data root also owns a source-code mirror.
    try:
        packaged_hook = Path(
            str(importlib.resources.files("flowmory").joinpath("flowmory_shell_hook.zsh"))
        ).resolve()
    except (ModuleNotFoundError, OSError, TypeError):
        packaged_hook = Path()
    return packaged_hook if packaged_hook.is_file() else checkout_hook


def _hook_fingerprint(hook: Path) -> str:
    """Short fingerprint of the hook bytes; refreshes trigger rewriting the block."""

    return hashlib.sha256(hook.read_bytes()).hexdigest()[:12]


def _block(hook: Path, *, fingerprint: str) -> str:
    """The block we write between the markers.

    The fingerprint line lets us detect when the on-disk hook script has
    been updated and refresh the block accordingly.
    """

    return (
        f"{MARKER_START}\n"
        f"# Auto-installed by `flowmory install-shell-hook`. Do not edit by hand.\n"
        f"# Remove with `flowmory uninstall-shell-hook`.\n"
        f"# FLOWMORY:SHELL-HOOK-FP: {fingerprint}\n"
        f"if [[ -t 0 && -t 1 && -f {str(hook)!r} ]]; then\n"
        f"  source {str(hook)!r}\n"
        f"fi\n"
        f"{MARKER_END}\n"
    )


def _existing_fingerprint(text: str) -> str | None:
    match = _FP_HEADER_RE.search(text)
    return match.group(1) if match else None


_BLOCK_RE = re.compile(
    rf"^{re.escape(MARKER_START)}.*?{re.escape(MARKER_END)}\s*\n?",
    re.MULTILINE | re.DOTALL,
)


def _has_block(text: str) -> bool:
    return MARKER_START in text and MARKER_END in text


def install(
    *,
    flowmory_root: Path,
    rc_path: Path | None = None,
) -> InstallResult:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def uninstall(*, rc_path: Path | None = None) -> InstallResult:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def is_installed(*, rc_path: Path | None = None) -> bool:
    """True if the rcfile currently contains our marker block."""

    rc = _resolve_rc(rc_path)
    if not rc.is_file():
        return False
    return _has_block(rc.read_text(encoding="utf-8"))


__all__ = [
    "DEFAULT_RC_PATHS",
    "InstallResult",
    "MARKER_END",
    "MARKER_START",
    "install",
    "is_installed",
    "uninstall",
]
