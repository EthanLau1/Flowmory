"""Launchd supervisor for the boot-and-six-hour full cycle."""

from __future__ import annotations

import sys
import json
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


def _startup_due(root: Path) -> tuple[Path, dict[str, object], str]:
    path = root / "state" / "schedule-policy.json"
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return path, {}, ""
    if not isinstance(policy, dict) or not policy.get("run_on_boot"):
        return path, {}, ""
    boot_id = _boot_id()
    return path, policy, boot_id if boot_id and boot_id != policy.get("last_boot_id") else ""


def run_supervisor(root: Path, *, interval_seconds: int = FULL_INTERVAL_SECONDS, force: bool = False) -> int:
    """Legacy system wakes delegate to the sole passive producer admission."""
    from flowmory.collection import refresh
    try:
        result = refresh(root)
    except Exception:
        return 1
    try:
        from flowmory import auto_backup
        auto_backup.run_scheduled_backup(root, force=False)
    except Exception:
        pass
    return 1 if (result.get('status') in {'error', 'blocked'}
                 or result.get('publication', {}).get('status') == 'error') else 0


__all__ = ["FULL_INTERVAL_SECONDS", "run_supervisor"]
