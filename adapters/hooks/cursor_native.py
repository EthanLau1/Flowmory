"""Cursor native ``sessionStart``/``sessionEnd`` bridge.

Cursor sends hook input as JSON on stdin and expects JSON on stdout. The
adapter forwards only the workspace and session identity; transcript, model,
and user metadata remain host-owned and are never persisted.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from adapters.hooks._common import first_field, root_hint, run_native_payload, native_session

ROOT_HINT = root_hint()


def _project_path(payload: dict[str, Any]) -> str | None:
    roots = payload.get("workspace_roots")
    if isinstance(roots, list):
        for value in roots:
            if isinstance(value, str) and value.strip():
                return value.strip()
    return first_field(payload, "cwd", "project_path")


def handle_payload(
    payload: dict[str, Any], *, root: Path, phase: str
) -> dict[str, Any]:
    """Handle one Cursor lifecycle payload without persisting host text."""

    normalized_phase = phase.strip().lower().replace("_", "-")
    project_path = _project_path(payload)
    session_id = first_field(payload, "session_id", "conversation_id", "sessionId")
    text = native_session(
        payload, root, "cursor", phase, project_path, session_id,
        start=normalized_phase == "session-start", end=normalized_phase == "session-end",
        task="Cursor agent session ended", label="Cursor",
    )
    return {"additional_context": text} if text else {}


def main() -> int:
    parser = argparse.ArgumentParser(prog="cursor-native")
    parser.add_argument("--root", type=Path, default=ROOT_HINT)
    parser.add_argument(
        "--phase", choices=("session-start", "session-end"), required=True
    )
    args = parser.parse_args()
    return run_native_payload(handle_payload, "cursor", args.root, args.phase, strip_bom=True)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["ROOT_HINT", "handle_payload", "main"]
