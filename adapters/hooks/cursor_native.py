"""Cursor native ``sessionStart``/``sessionEnd`` bridge.

Cursor sends hook input as JSON on stdin and expects JSON on stdout. The
adapter forwards only the workspace and session identity; transcript, model,
and user metadata remain host-owned and are never persisted.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from adapters.hooks._common import first_field, root_hint, run_native_payload, structured_handoff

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
    if not project_path or not session_id:
        return {}

    host_proof = {
        "integration": "cursor-hook",
        "event": phase,
        "session_id": session_id,
    }
    from flowmory import lifecycle

    if normalized_phase == "session-start":
        result = lifecycle.start(
            root,
            tool="cursor",
            project_path=project_path,
            session_id=session_id,
            source="native-hook",
            host_proof=host_proof,
        )
        if not result.context_markdown:
            return {}
        return {"additional_context": result.context_markdown}

    if normalized_phase == "session-end":
        lifecycle.stop(
            root,
            tool="cursor",
            project_path=project_path,
            session_id=session_id,
            task="Cursor agent session ended",
            handoff_summary=structured_handoff(payload),
            source="native-hook",
            host_proof=host_proof,
        )
        return {}

    raise ValueError(f"unsupported Cursor hook phase: {phase}")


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
