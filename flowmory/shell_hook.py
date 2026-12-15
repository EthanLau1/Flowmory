"""Read historical shell-hook markers without changing native profiles.

The bundled hook and marker reader remain available for source
inspection. Installation, refresh and removal are retired before any effect;
Flowmory never cleans existing user shell configuration automatically.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path



MARKER_START = "# FLOWMORY:SHELL-HOOK-START"
MARKER_END = "# FLOWMORY:SHELL-HOOK-END"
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
