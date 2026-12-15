"""Codex CLI native ``SessionStart``/``SessionEnd`` bridge.

The hook receives JSON on stdin and must emit JSON only on stdout.  It keeps
host prompt/transcript fields out of the persisted event and fails open so a
memory integration cannot break Codex itself.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from adapters.hooks._common import (
    analysis_job,
    first_field,
    host_results,
    root_hint,
    run_native_payload,
)

ROOT_HINT = root_hint()


def _session_id(payload: dict[str, Any]) -> str | None:
    return first_field(payload, "session_id", "sessionId", "thread_id", "threadId")


def handle_payload(
    payload: dict[str, Any], *, root: Path, phase: str
) -> dict[str, Any]:
    """Handle one Codex lifecycle payload without persisting host text."""

    normalized_phase = phase.strip().lower()
    if analysis_job():
        return {}
    project_path = first_field(payload, "cwd", "project_path")
    session_id = _session_id(payload)
    if not project_path or not session_id:
        return {}
    host_proof = {
        "integration": "codex-hook",
        "event": phase,
        "session_id": session_id,
    }
    if normalized_phase in {"sessionstart", "userpromptsubmit"}:
        from adapters.hooks.readonly_brief_hook import read_brief_for_host, workspace_path

        return read_brief_for_host(
            root,
            tool="codex",
            project_path=workspace_path(payload),
            task_id=payload.get("task_id"),
            phase=phase,
            task_prompt=payload.get("prompt") if normalized_phase == "userpromptsubmit" else None,
        )

    if normalized_phase in {"sessionend", "stop"}:
        from flowmory import lifecycle

        summary = host_results(payload, host="codex")
        lifecycle.stop(
            root.expanduser().resolve(),
            tool="codex",
            project_path=project_path,
            session_id=session_id,
            task="Codex host stopped; completion unknown",
            task_id=str((summary or {}).get("task_id") or payload.get("turn_id") or "") or None,
            handoff_summary=summary,
            source="native-hook",
            host_proof=host_proof,
        )
        return {}

    raise ValueError(f"unsupported Codex hook phase: {phase}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT_HINT)
    parser.add_argument(
        "--phase", choices=("SessionStart", "UserPromptSubmit", "SessionEnd", "Stop"), required=True
    )
    args = parser.parse_args()
    if args.phase in {"SessionStart", "UserPromptSubmit"}:
        from adapters.hooks.readonly_brief_hook import read_native_stdin

        print(json.dumps(read_native_stdin(args.root, "codex", args.phase), ensure_ascii=False))
        return 0
    return run_native_payload(handle_payload, "codex", args.root, args.phase, resolve_root=False)


if __name__ == "__main__":
    raise SystemExit(main())
