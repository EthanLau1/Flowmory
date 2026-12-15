"""Gemini CLI native ``SessionStart``/``SessionEnd`` bridge.

Gemini CLI supplies hook input as JSON on stdin and parses JSON from stdout.
Only bounded lifecycle metadata is forwarded to Flowmory; prompt and
transcript fields are deliberately ignored.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from adapters.hooks._common import first_field, root_hint, run_native_payload, structured_handoff

ROOT_HINT = root_hint()


def handle_payload(
    payload: dict[str, Any], *, root: Path, phase: str
) -> dict[str, Any]:
    """Handle one Gemini CLI lifecycle payload without persisting host text."""

    normalized_phase = phase.strip().lower()
    project_path = first_field(payload, "cwd", "project_path")
    session_id = first_field(payload, "session_id", "sessionId")
    if not project_path or not session_id:
        return {}
    host_proof = {
        "integration": "gemini-cli-hook",
        "event": phase,
        "session_id": session_id,
    }
    from flowmory import lifecycle

    if normalized_phase == "sessionstart":
        result = lifecycle.start(
            root,
            tool="gemini-cli",
            project_path=project_path,
            session_id=session_id,
            source="native-hook",
            host_proof=host_proof,
        )
        if not result.context_markdown:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": result.context_markdown,
            }
        }

    if normalized_phase == "sessionend":
        lifecycle.stop(
            root,
            tool="gemini-cli",
            project_path=project_path,
            session_id=session_id,
            task="Gemini CLI session ended",
            handoff_summary=structured_handoff(payload),
            source="native-hook",
            host_proof=host_proof,
        )
        return {}

    raise ValueError(f"unsupported Gemini CLI hook phase: {phase}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT_HINT)
    parser.add_argument("--phase", choices=("SessionStart", "SessionEnd"), required=True)
    args = parser.parse_args()
    return run_native_payload(handle_payload, "gemini CLI", args.root, args.phase)


if __name__ == "__main__":
    raise SystemExit(main())
