"""Minimax agent rules watcher → emit workflow_observation events.

Minimax exposes per-agent rule files under
``~/.minimax/agents/<name>/agent.md``. This adapter diffs the directory
against a content hash stamp and emits an event per changed file. The
goal is the same as Trae/Kiro/Antigravity: light footprint, no chat
transcript access required.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


STAMP_FILENAME = ".flowmory-minimax-state.json"


def main() -> int:
    parser = argparse.ArgumentParser(prog="minimax-attach")
    parser.add_argument("--root", required=True)
    parser.add_argument(
        "--agents",
        default=os.environ.get("MINIMAX_AGENTS_DIR", str(Path.home() / ".minimax" / "agents")),
    )
    args = parser.parse_args()
    root = Path(args.root).expanduser().resolve()
    agents = Path(args.agents).expanduser()
    if not agents.is_dir():
        return 0

    try:
        from adapters.hooks._common import observe_notes
    except ImportError:
        return 1
    return observe_notes(root, STAMP_FILENAME, sorted(agents.glob("**/agent.md")),
                         tool="minimax", tag="agent-rules")


if __name__ == "__main__":
    sys.exit(main())
