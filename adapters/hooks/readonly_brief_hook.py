"""Lock-bounded, strictly read-only startup brief reader for host hooks.

Never acquires a writer lock, never creates runtime directories, never writes
central events or receipts, and never falls back to unlocked reads or $PWD
guessing. The parent limits the worker to 500ms and fails open with `{}`.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

READ_LOCK_TIMEOUT_SECONDS = 0.35
TOTAL_BUDGET_SECONDS = 0.50
# Stop waiting for a busy lock before the parent kills the worker. An
# immediately available lock may still be used during this final interval.
READ_RESERVE_SECONDS = 0.05
BRIEF_MAX_BYTES = 4096

ROOT_HINT = Path(
    os.environ.get("FLOWMORY_ROOT")
    or str(Path.home() / "Library/Application Support/flowmory-runtime/flowmory")
)


MAX_INPUT_BYTES = 64 * 1024
_BLOCKED = "Flowmory startup blocked: "
_REASONS = frozenset({
    "invalid_input", "input_too_large", "workspace_unavailable", "runtime_unavailable",
    "lock_timeout", "restore_pending", "read_error", "worker_failed", "brief_invalid",
    "publication_missing", "publication_invalid", "publication_paused", "publication_unavailable",
    "project_paused", "source_authority_invalidated", "scoped_source_unavailable",
    "decision_release_outdated", "important_rules_exceed_token_budget",
})


def _blocked(reason: str) -> dict:
    # Neither exception messages nor reasons from published files are trusted.
    if not isinstance(reason, str) or reason not in _REASONS:
        reason = "publication_unavailable"
    print(_BLOCKED + reason, file=sys.stderr)
    return {}


def workspace_path(payload: dict) -> str | None:
    """All supplied workspace fields must identify one absolute directory."""
    paths = set()
    for key, value in payload.items():
        field = str(key).replace("_", "").lower()
        if field == "workspacepaths":
            if not isinstance(value, list) or len(value) != 1:
                return None
            value = value[0]
        elif field not in {"cwd", "projectpath", "workspacepath"}:
            continue
        if not isinstance(value, str) or not Path(value.strip()).is_absolute():
            return None
        paths.add(Path(value.strip()))
    return str(paths.pop()) if len(paths) == 1 else None


def _bounded_read(root, tool, phase, *, input_text=None, native=False, lock_timeout=READ_LOCK_TIMEOUT_SECONDS):
    if os.environ.get("FLOWMORY_ANALYSIS_JOB") == "1":
        return {}
    # The parent owns the deadline, including stdin and every filesystem read.
    # Killing and reaping the reader releases its lock without changing host timers.
    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
    args = [sys.executable, "-I", "-m", "adapters.hooks.readonly_brief_hook",
            "--worker", "--root", os.fspath(root),
            "--acquire-deadline", str(deadline - READ_RESERVE_SECONDS),
            "--tool", tool, "--phase", phase, "--lock-timeout", str(lock_timeout)]
    if native:
        args.append("--native")
    if input_text is None and isinstance(sys.stdin, io.StringIO):
        input_text = sys.stdin.read(MAX_INPUT_BYTES + 1)
    try:
        with subprocess.Popen(args, stdin=sys.stdin if input_text is None else subprocess.PIPE,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as reader:
            try:
                output, diagnostic = reader.communicate(input_text, timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                reader.kill()
                raise
        if reader.returncode:
            return _blocked("worker_failed")
        packet = json.loads(output)
        if not isinstance(packet, dict):
            return _blocked("worker_failed")
        if not packet:
            # Do not relay tracebacks, paths, warnings or arbitrary child output.
            reason = diagnostic.strip().removeprefix(_BLOCKED)
            return _blocked(reason if reason in _REASONS else "worker_failed")
        return packet
    except subprocess.TimeoutExpired:
        print("Flowmory startup deadline exceeded", file=sys.stderr)
    except (OSError, ValueError):
        return _blocked("worker_failed")
    return {}


def read_brief_for_host(root: Path, *, tool: str, project_path: str | None,
                        phase: str = "SessionStart", task_id: str | None = None,
                        task_prompt: str | None = None,
                        lock_timeout: float = READ_LOCK_TIMEOUT_SECONDS) -> dict[str, Any]:
    if not project_path:
        return _blocked("invalid_input")
    request = {"cwd": project_path, "task_id": task_id}
    if isinstance(task_prompt, str):
        from flowmory.dual_docs import TASK_PROMPT_MAX_CHARS

        request["prompt"] = task_prompt[:TASK_PROMPT_MAX_CHARS]
    return _bounded_read(root, tool, phase, input_text=json.dumps(request, ensure_ascii=False),
                         lock_timeout=lock_timeout)


def read_native_stdin(root: Path, tool: str, phase: str) -> dict[str, Any]:
    return _bounded_read(root, tool, phase, native=True)


def _read_once(root: str, tool: str, project_path: str, phase: str,
               task_id: str | None, lock_timeout: float, *,
               task_prompt: str | None = None, acquire_deadline: float | None = None) -> dict[str, Any]:
    from flowmory.context_delivery import startup_brief
    from flowmory.runtime_lock import RestorePendingError, RuntimeBusyError, guard
    from flowmory.unified_products import PublicationUnavailable

    try:
        root = Path(root).expanduser().resolve()
        if not root.is_dir():
            return _blocked("runtime_unavailable")
        with guard(root, read_only=True, timeout=lock_timeout, acquire_deadline=acquire_deadline):
            text = startup_brief(root, project_path, task_id, task_prompt=task_prompt, raise_on_unavailable=True)
            if not text:
                return _blocked("brief_invalid")
    except RestorePendingError:
        return _blocked("restore_pending")
    except RuntimeBusyError:
        return _blocked("lock_timeout")
    except PublicationUnavailable as exc:
        return _blocked(exc.reason)
    except ValueError as exc:
        if str(exc) in {"important_rules_exceed_token_budget", "decision_release_outdated"}:
            return _blocked(str(exc))
        return _blocked("read_error")
    except (OSError, RuntimeError, TypeError, KeyError):
        return _blocked("read_error")

    if tool == "antigravity":
        return {"injectSteps": [{"ephemeralMessage": text}]}
    if tool in {"claude-code", "codex"}:
        return {
            "hookSpecificOutput": {
                "hookEventName": phase,
                "additionalContext": text,
            }
        }
    return {"context_markdown": text}


def _read_request(args) -> dict:
    # Load the lock and publication dependencies while the host prepares stdin.
    # Do not acquire a lock or touch the workspace until input is validated.
    from flowmory import harvest, unified_products  # noqa: F401

    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        return _blocked("input_too_large")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return _blocked("invalid_input")
    if not isinstance(payload, dict) or not (cwd := workspace_path(payload)):
        return _blocked("invalid_input")
    if args.native:
        if args.tool == "antigravity":
            from adapters.hooks.antigravity_native import _session_id
        elif args.tool == "codex":
            from adapters.hooks.codex_native import _session_id
        else:
            from adapters.hooks.claude_code_session_start import _session_id
        if not _session_id(payload):
            return _blocked("invalid_input")
    task_prompt = None
    if args.phase.casefold() == "userpromptsubmit" and args.tool in {"codex", "claude-code"}:
        prompt = payload.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            task_prompt = prompt
    return _read_once(args.root, args.tool, cwd, args.phase, payload.get("task_id"), args.lock_timeout,
                      task_prompt=task_prompt, acquire_deadline=args.acquire_deadline)


def main() -> int:
    parser = argparse.ArgumentParser(prog="flowmory-readonly-brief-hook")
    parser.add_argument("--root", type=Path, default=ROOT_HINT)
    parser.add_argument("--tool", required=True)
    parser.add_argument("--phase", default="SessionStart")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--native", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--acquire-deadline", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--lock-timeout", type=float, default=READ_LOCK_TIMEOUT_SECONDS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        result = _read_request(args)
    else:
        result = _bounded_read(args.root, args.tool, args.phase)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
