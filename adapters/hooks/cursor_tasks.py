"""Cursor project companion event adapter.

Cursor is a VS Code family IDE, but its local session storage is not a stable
public lifecycle API. This adapter only consumes the explicit project contract
``.flowmory/events.jsonl``. It never interprets Cursor database or
transcript files as native proof.
"""

from __future__ import annotations

from adapters.hooks.vscode_tasks import main as run_tasks


def main() -> int:
    return run_tasks(tool="cursor")


if __name__ == "__main__":
    raise SystemExit(main())
