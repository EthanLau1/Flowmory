"""Observe TRAE and TRAE Solo local session indexes without reading messages."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlparse

from flowmory import lifecycle
from adapters.hooks._common import observe_once, load_session_json, seen_session_events


def _workspace(path: Path) -> str | None:
    payload = load_session_json(path)
    if not isinstance(payload, dict):
        return None
    folder = payload.get("folder")
    if not isinstance(folder, str) or not folder:
        workspace = payload.get("workspace")
        if not isinstance(workspace, str) or not workspace:
            return None
        parsed_workspace = urlparse(workspace)
        workspace_path = Path(
            unquote(parsed_workspace.path)
            if parsed_workspace.scheme == "file"
            else workspace
        )
        workspace_payload = load_session_json(workspace_path)
        folders = (
            workspace_payload.get("folders")
            if isinstance(workspace_payload, dict)
            else None
        )
        first = folders[0] if isinstance(folders, list) and folders else None
        folder = first.get("path") if isinstance(first, dict) else None
        if isinstance(folder, str) and folder and not Path(folder).is_absolute():
            folder = str((workspace_path.parent / folder).resolve())
    if not isinstance(folder, str) or not folder:
        return None
    parsed = urlparse(folder)
    return unquote(parsed.path) if parsed.scheme == "file" else folder


def _item(database: Path, query: str, parameters: tuple = ()) -> str:
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            row = connection.execute(query, parameters).fetchone()
    except (OSError, sqlite3.Error):
        return ""
    return row[0] if row and isinstance(row[0], str) else ""


def _session_ids(database: Path) -> tuple[str, ...]:
    try:
        payload = json.loads(_item(database, "SELECT value FROM ItemTable WHERE key = ?",
                                   ("icube_session_agent_map",)))
    except json.JSONDecodeError:
        return ()
    return tuple(payload) if isinstance(payload, dict) else ()


def _solo_route_session(database: Path) -> str | None:
    value = _item(database, "SELECT value FROM ItemTable WHERE key LIKE 'solo-lite:route:%' LIMIT 1")
    prefix = "/session/"
    return value.split(prefix, 1)[1] if value.startswith(prefix) else None


def observe_solo_route(
    root: Path,
    storage: Path,
    database: Path,
    seen: set[str],
    *,
    settle_seconds: float,
) -> None:
    session_id = _solo_route_session(database)
    if not session_id or not storage.is_dir():
        return
    candidates: list[tuple[float, str]] = []
    for workspace_dir in storage.iterdir():
        workspace = _workspace(workspace_dir / "workspace.json")
        state_database = workspace_dir / "state.vscdb"
        if not workspace or not state_database.is_file():
            continue
        try:
            candidates.append((state_database.stat().st_mtime, workspace))
        except OSError:
            continue
    if not candidates:
        return
    _, workspace = max(candidates)
    start_key = f"trae-solo:start:route:{session_id}"
    observe_once(seen, start_key, lifecycle.start, root, 'trae-solo', workspace, session_id)
    try:
        settled = database.stat().st_mtime <= time.time() - settle_seconds
    except OSError:
        settled = False
    stop_key = f"trae-solo:stop:route:{session_id}"
    if settled:
        observe_once(seen, stop_key, lifecycle.stop, root, 'trae-solo', workspace, session_id,
                     task='TRAE Solo local session observed idle')


def observe(
    root: Path,
    storage: Path,
    tool: str,
    seen: set[str],
    *,
    settle_seconds: float,
) -> None:
    if not storage.is_dir():
        return
    cutoff = time.time() - settle_seconds
    for workspace_dir in storage.iterdir():
        workspace = _workspace(workspace_dir / "workspace.json")
        database = workspace_dir / "state.vscdb"
        if not workspace or not database.is_file():
            continue
        try:
            settled = database.stat().st_mtime <= cutoff
        except OSError:
            settled = False
        for session_id in _session_ids(database):
            start_key = f"{tool}:start:{workspace_dir.name}:{session_id}"
            observe_once(seen, start_key, lifecycle.start, root, tool, workspace, session_id)
            stop_key = f"{tool}:stop:{workspace_dir.name}:{session_id}"
            if settled:
                observe_once(seen, stop_key, lifecycle.stop, root, tool, workspace, session_id,
                             task=f'{tool} local session observed idle')


def main() -> int:
    parser = argparse.ArgumentParser(prog="trae-sessions")
    parser.add_argument("--root", required=True)
    parser.add_argument("--settle-seconds", type=float, default=30.0)
    args = parser.parse_args()
    root = Path(args.root).expanduser().resolve()
    with seen_session_events(root, "trae") as seen:
        base = Path.home() / "Library" / "Application Support"
        for tool, app_dir in (("trae", "Trae"), ("trae-solo", "TRAE SOLO")):
            observe(
                root,
                base / app_dir / "User" / "workspaceStorage",
                tool,
                seen,
                settle_seconds=args.settle_seconds,
            )
        observe_solo_route(
            root,
            base / "TRAE SOLO" / "User" / "workspaceStorage",
            base / "TRAE SOLO" / "User" / "globalStorage" / "state.vscdb",
            seen,
            settle_seconds=args.settle_seconds,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
