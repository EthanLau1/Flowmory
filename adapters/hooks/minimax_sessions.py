"""Observe MiniMax Code session metadata without reading conversation content."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from flowmory import lifecycle
from adapters.hooks._common import seen_session_events


def _sessions(database: Path) -> tuple[dict[str, object], ...]:
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT record_json FROM local_runtime_sessions"
            ).fetchall()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return ()

    sessions: list[dict[str, object]] = []
    for row in rows:
        try:
            payload = json.loads(row[0]) if row and isinstance(row[0], str) else None
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            sessions.append(payload)
    return tuple(sessions)


def observe(root: Path, database: Path, seen: set[str]) -> None:
    if not database.is_file():
        return
    for item in _sessions(database):
        session_id = str(item.get("sessionId") or "")
        workspace = str(item.get("workspaceDir") or "")
        if not session_id or not workspace:
            continue
        start_key = f"start:{session_id}"
        if start_key not in seen:
            lifecycle.start(
                root,
                tool="minimax",
                project_path=workspace,
                session_id=session_id,
                source="watcher-observed",
            )
            seen.add(start_key)

        stop_key = f"stop:{session_id}"
        if item.get("status") == "finished" and stop_key not in seen:
            lifecycle.stop(
                root,
                tool="minimax",
                project_path=workspace,
                session_id=session_id,
                task="MiniMax Code local session observed finished",
                source="watcher-observed",
            )
            seen.add(stop_key)


def main() -> int:
    parser = argparse.ArgumentParser(prog="minimax-sessions")
    parser.add_argument("--root", required=True)
    parser.add_argument(
        "--database",
        default=str(Path.home() / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite"),
    )
    args = parser.parse_args()
    root = Path(args.root).expanduser().resolve()
    with seen_session_events(root, "minimax") as seen:
        observe(root, Path(args.database).expanduser(), seen)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
