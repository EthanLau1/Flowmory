"""Claude Code ``Stop`` hook → emit a session_summary event.

Claude Code invokes hooks via ``claude-code`` CLI which passes hook
context as JSON on stdin. The hook is configured in
``~/.claude/settings.json``::

    {
      "hooks": {
        "Stop": [
          {
            "matcher": "",
            "hooks": [
              {
                "type": "command",
                "command": "python /path/to/adapters/hooks/claude_code_stop.py"
              }
            ]
          }
        ]
      }
    }

The hook reads the captured transcript (last user message + last
assistant message) and emits a single ``session_summary`` event into
the central in-box. Failures are swallowed: a broken memory bridge
must never break a Claude Code session.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from adapters.hooks._common import first_field, analysis_job, host_results

ROOT_HINT = Path(
    os.environ.get("FLOWMORY_ROOT")
    or str(Path.home() / "Library/Application Support/flowmory-runtime/flowmory")
)


def _project_path(payload: dict) -> str | None:
    path = first_field(payload, "cwd", "project_path")
    workspace = payload.get("workspace")
    if path or not isinstance(workspace, dict):
        return path
    return first_field(workspace, "project_dir")


def _safe_load_stdin() -> dict:
    try:
        return json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return {}


def main() -> int:
    if analysis_job():
        return 0
    hook_input = _safe_load_stdin()
    project_path = _project_path(hook_input)
    session_id = first_field(hook_input, "session_id", "sessionId")
    if not project_path or not session_id:
        return 0
    handoff_summary = host_results(hook_input, host="claude-code")
    task_id = hook_input.get("task_id")
    if task_id is None and handoff_summary:
        task_id = handoff_summary.get("task_id")
    try:
        from flowmory.lifecycle import stop

        stop(
            ROOT_HINT,
            tool="claude-code",
            project_path=str(project_path),
            session_id=session_id,
            task_id=str(task_id) if task_id else None,
            task="Claude host stopped; completion unknown",
            handoff_summary=handoff_summary,
            source="native-hook",
            host_proof={
                "integration": "claude-code-hook",
                "event": "Stop",
                "session_id": session_id,
            },
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"claude_code_stop hook failed: {exc}\n")
        return 0


if __name__ == "__main__":
    sys.exit(main())
