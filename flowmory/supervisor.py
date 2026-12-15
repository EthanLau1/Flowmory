"""Compatibility entry for passive refresh and scheduled local backup."""

from __future__ import annotations

import sys
import subprocess
from pathlib import Path


FULL_INTERVAL_SECONDS = 21600
SCHEDULE_GRACE_SECONDS = 0


def _boot_id() -> str:
    if sys.platform != "darwin":
        return ""
    try:
        result = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def run_supervisor(root: Path, *, interval_seconds: int = FULL_INTERVAL_SECONDS, force: bool = False) -> int:
    """Legacy system wakes delegate to the sole passive producer admission."""
    from flowmory.collection import run_refresh

    return run_refresh(root, scheduled_backup=True)


__all__ = ["FULL_INTERVAL_SECONDS", "run_supervisor"]
