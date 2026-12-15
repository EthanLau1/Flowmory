"""Antigravity brain/task watcher → emit workflow_observation events.

Antigravity stores brain / task notes under ``~/.agents/brain`` and
``~/.agents/tasks``. The adapter diffs the directory against a stamp
file and emits an event per new or modified markdown note.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


STAMP_FILENAME = ".flowmory-antigravity-state.json"


def main() -> int:
    parser = argparse.ArgumentParser(prog="antigravity-watch")
    parser.add_argument("--root", required=True)
    parser.add_argument(
        "--brain",
        default=os.environ.get("ANTIGRAVITY_BRAIN_DIR", str(Path.home() / ".agents" / "brain")),
    )
    parser.add_argument(
        "--tasks",
        default=os.environ.get("ANTIGRAVITY_TASKS_DIR", str(Path.home() / ".agents" / "tasks")),
    )
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    try:
        from adapters.hooks._common import observe_notes
    except ImportError:
        return 1
    directories = (Path(source).expanduser() for source in (args.brain, args.tasks))
    notes = (note for folder in directories if folder.is_dir() for note in sorted(folder.glob("*.md")))
    return observe_notes(root, STAMP_FILENAME, notes, tool="antigravity")


if __name__ == "__main__":
    sys.exit(main())
