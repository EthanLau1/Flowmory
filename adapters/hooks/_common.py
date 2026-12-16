"""Helper utilities shared by all IDE adapters."""

from __future__ import annotations

import json
import hashlib
import os
import re
import sys
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

_SENSITIVE_PATH_RE = re.compile(
    r"(^|/)(?:\.env(?:\.[^/]+)?|credentials|id_rsa|id_ed25519|secrets?(?:/|$)|tokens?(?:/|$))",
    re.IGNORECASE,
)


def bounded_excerpt(value: str, limit: int = 1000) -> str:
    """Bound presentation while retaining beginning, ending and an omission mark."""
    if len(value) <= limit:
        return value
    marker = f" [truncated: {len(value)} original characters] "
    budget = max(0, limit - len(marker))
    head = (budget * 2) // 3
    tail = budget - head
    return value[:head] + marker + (value[-tail:] if tail else "")


def redact_paths(paths: Iterable[str]) -> list[str]:
    """Return ``paths`` with any sensitive entry replaced by ``<REDACTED:path>``."""

    out: list[str] = []
    for raw in paths:
        p = str(raw)
        if _SENSITIVE_PATH_RE.search(p):
            out.append("<REDACTED:path>")
        else:
            out.append(p)
    return out


def structured_handoff(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return only an explicit structured handoff object from host input.

    Ordinary task, prompt, and transcript fields are intentionally ignored;
    lifecycle hooks may forward a handoff only when the host names one of the
    supported structured fields.
    """

    for key in ("handoff", "handoff_summary", "task_summary"):
        value = payload.get(key)
        if isinstance(value, dict):
            return value
    return None


def analysis_job() -> bool:
    return os.environ.get("FLOWMORY_ANALYSIS_JOB") == "1"


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "\n".join(_text(v.get("text", "")) for v in value
                         if isinstance(v, dict) and v.get("type") in {"text", "output_text", "input_text"})
    return ""


def _assistant_report(value: str) -> str:
    value = re.sub(r"(?is)<think>.*?</think>", "", value)
    return value.split("<think>", 1)[0].strip()


def agy_observed_output(value: str) -> str:
    """Keep native file values and source ahead of AGY presentation metadata."""
    file_path = re.search(r"(?m)^File Path: .+$", value)
    file_lines = re.findall(r"(?m)^\d+: ?(.*)$", value)
    if not file_path or "\nShowing lines " not in value or not file_lines:
        return value
    prefix = "Observed AGY step output (status unknown): "
    observed = prefix if value.startswith(prefix) else ""
    return observed + file_path[0][:240] + "\n" + "\n".join(file_lines)


def _native_tool_output(value: str) -> str | None:
    """Keep exit/output ahead of long MCP command metadata; ignore tool inventories."""
    raw = value.strip()
    if raw.startswith("Script completed") and "\nOutput:" in raw:
        raw = raw.split("\nOutput:", 1)[1].strip()
    envelopes = []
    decoder = json.JSONDecoder()
    try:
        while raw:
            outer, end = decoder.raw_decode(raw)
            envelopes.append(outer)
            raw = raw[end:].lstrip()
    except (ValueError, TypeError):
        return value
    def inventory(item: Any) -> bool:
        return (isinstance(item, list) and bool(item) and all(
            isinstance(tool, dict) and isinstance(tool.get("name"), str)
            and isinstance(tool.get("description"), str)
            and set(tool) <= {"name", "description", "inputSchema", "parameters", "annotations"}
            for tool in item
        ))
    parsed = []
    for outer in envelopes:
        if inventory(outer):
            continue
        if not isinstance(outer, dict):
            return value
        if not isinstance(outer.get("content"), list):
            parsed.append(outer)
            continue
        for block in outer["content"]:
            if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
                return value
            try:
                parsed.append(json.loads(block["text"]))
            except (ValueError, TypeError):
                return value
    if not parsed:
        return None if envelopes else value
    if parsed and all(inventory(item) for item in parsed):
        return None
    outputs = []
    for result in parsed:
        if (not isinstance(result, dict) or type(result.get("exit_code")) is not int
                or not isinstance(result.get("output"), str)):
            return value
        output = result["output"]
        tests = re.findall(r"\bRan\s*\d+\s*tests\b[^\n]*", output, flags=re.IGNORECASE)
        test_report = f"; test_report: {tests[-1][:100]}" if tests else ""
        command = result.get("command")
        command_note = "; command: " + str(command)[:200] if isinstance(command, (str, list)) else ""
        outputs.append(f"exit_code={result['exit_code']}{test_report}; output: {output}{command_note}")
    return "\n".join(outputs) if outputs else value


def _observed_output(value: str, *, locator: str = "") -> str:
    """Keep cleaned tool text; label the byte bound instead of hiding its tail."""
    from flowmory.privacy import redact_text

    clean, _ = redact_text(value)
    if locator:
        safe_locator = re.sub(r"[^A-Za-z0-9_.:= -]", "_", locator)[:100]
        clean = f"[source {safe_locator}]\n{clean}"
    raw = clean.encode("utf-8")
    limit = 14 * 1024  # below the event's 16 KiB per-field limit
    if len(raw) <= limit:
        return clean
    marker = f"\n[capture incomplete: middle omitted from {len(raw)} UTF-8 bytes]\n"
    half = (limit - len(marker.encode("utf-8"))) // 2
    return (raw[:half].decode("utf-8", errors="ignore") + marker
            + raw[-half:].decode("utf-8", errors="ignore"))


def _assistant_handoff(text: str, results: list[str]) -> dict[str, Any] | None:
    """Parse only an explicit final assistant report, without verifying its claims."""
    from flowmory.handoff import MAX_HANDOFF_ITEMS

    if len(text) > 16384:
        return None
    raw = text.strip()
    if "```" in raw:
        fences = re.findall(r"```json\s*\n?(.*?)```", raw, flags=re.DOTALL)
        if len(fences) != 1 or raw.count("```") != 2:
            return None
        raw = fences[0].strip()
    try:
        report = json.loads(raw)
    except (ValueError, TypeError):
        return None
    required = ("task_id", "objective", "current_state", "next_action")
    if not isinstance(report, dict) or any(
        not isinstance(report.get(key), str) or not report[key].strip() for key in required
    ):
        return None
    if any(ord(char) < 32 for char in report["task_id"]):
        return None
    if not isinstance(report.get("continuation_ref", ""), str):
        return None
    for field in ("decisions", "changes", "risks", "open_questions"):
        items = report.get(field, [])
        if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
            return None
    label = "Assistant report (unverified): "
    def reported(value: str, prefix: str = label) -> str:
        return _observed_output(prefix + redact_paths([value.strip()])[0])
    summary = {
        "task_id": reported(report["task_id"], prefix=""),
        "objective": reported(report["objective"]),
        "current_state": reported(report["current_state"]),
        "next_action": reported(report["next_action"],
                               prefix="Assistant proposal (unverified): "),
        # Assistant-supplied test claims are deliberately excluded. Native outputs
        # remain observations, and never become verification_status=passed here.
        "verifications": results[-MAX_HANDOFF_ITEMS:],
        "report_status": "unverified",
    }
    if report.get("continuation_ref", "").strip():
        summary["continuation_ref"] = reported(report["continuation_ref"], prefix="")
    for field in ("decisions", "changes", "risks", "open_questions"):
        summary[field] = [reported(item) for item in report.get(field, []) if item.strip()]
    summary["open_questions"].append("Task completion and claim support require independent verification.")
    return summary


def host_results(payload: Mapping[str, Any], *, host: str) -> dict[str, Any] | None:
    """Extract bounded observed outputs, not user requests or inferred success.

    Transcript paths must come from native hook input. Unsupported records
    are ignored; only the tail and the latest user/turn boundary are considered.
    """
    explicit = structured_handoff(payload)
    if explicit is not None:
        return explicit
    if analysis_job():
        return None
    rows = payload.get("transcript") or payload.get("messages") or []
    capture_notes: list[str] = []
    native_source = {}
    path = payload.get("transcript_path") or payload.get("transcriptPath")
    if isinstance(path, str) and path and not _SENSITIVE_PATH_RE.search(path):
        try:
            with Path(path).expanduser().open("rb") as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - 131072))
                data = stream.read(131072)
            native_source = {"kind": "native-transcript", "path": str(Path(path).expanduser()),
                             "capture": "tail window", "window_bytes": len(data),
                             "original_bytes": size, "truncated": size > len(data)}
            lines = data.splitlines()
            if size > 131072:
                capture_notes.append("Capture window limited to last 131072 transcript bytes; earlier records not copied.")
                lines = lines[1:]
            if len(lines) > 160:
                capture_notes.append("Capture window limited to last 160 transcript records.")
            rows = []
            for line in lines[-160:]:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        except OSError:
            rows = []
    if not isinstance(rows, list):
        rows = []
    if len(rows) > 160:
        capture_notes.append("Capture window limited to last 160 transcript records.")
    calls: dict[str, str] = {}
    results: list[str] = []
    assistant = ""
    boundary = ""
    native_turn = ""
    for row in rows[-160:]:
        if not isinstance(row, dict):
            continue
        msg = row.get("message") or row.get("payload") or row
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type", row.get("type"))
        if host == "antigravity" and kind in {"USER_INPUT", "EPHEMERAL_MESSAGE", "PLANNER_RESPONSE", "GENERIC"}:
            # AGY's native JSONL is a step log, not a role-based chat transcript.
            if kind == "USER_INPUT":
                calls, results, assistant = {}, [], ""
                boundary = str(row.get("step_index", ""))
            elif row.get("status") == "DONE":
                if kind == "GENERIC" and _text(row.get("content")):
                    output = agy_observed_output(_text(row["content"]))
                    results.append(_observed_output(
                        f"Observed AGY step output (status unknown): {output}",
                        locator=f"step_index={row['step_index']}" if "step_index" in row else ""))
                elif kind == "PLANNER_RESPONSE":
                    assistant = _text(row.get("content")) or assistant
            continue
        if kind in {"task_started", "turn_started"} or row.get("type") == "turn_context":
            native_turn = str(msg.get("turn_id") or native_turn)
        role = msg.get("role", row.get("type"))
        content = msg.get("content")
        blocks = content if isinstance(content, list) else []
        is_result = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks)
        if (role in {"user", "human"} and not is_result) or kind in {"user_message", "turn_started", "task_started"}:
            calls, results, assistant = {}, [], ""
            boundary = str(row.get("uuid") or msg.get("turn_id") or row.get("timestamp") or "")
        if role == "assistant" or kind == "agent_message":
            assistant = _text(content) or _text(msg.get("message")) or assistant
        if kind in {"function_call", "custom_tool_call"}:
            calls[str(msg.get("call_id"))] = str(msg.get("name") or "tool")
        if kind in {"function_call_output", "custom_tool_call_output"}:
            name = calls.get(str(msg.get("call_id")), "tool")
            raw_output = msg.get("output")
            output = _text(raw_output) if isinstance(raw_output, list) else str(raw_output or "")
            output = _native_tool_output(output)
            if output:
                results.append(_observed_output(
                    f"Observed {name} output (status unknown): {output}",
                    locator=f"call_id={msg['call_id']}" if msg.get("call_id") else ""))
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls[str(block.get("id"))] = str(block.get("name") or "tool")
            if block.get("type") == "tool_result":
                name = calls.get(str(block.get("tool_use_id")), "tool")
                output = _native_tool_output(_text(block.get("content")))
                if output:
                    status = "FAIL" if block.get("is_error") else "status unknown"
                    results.append(_observed_output(
                        f"Observed {name} output ({status}): {output}",
                        locator=f"call_id={block['tool_use_id']}" if block.get("tool_use_id") else ""))
    assistant = _assistant_report(_text(payload.get("last_assistant_message")) or assistant)
    if not assistant and not results:
        return None
    reported_handoff = _assistant_handoff(assistant, results) if assistant else None
    if len(results) > 8:
        capture_notes.append(f"Capture incomplete: {len(results) - 8} earlier tool observations omitted; last 8 retained.")
    if reported_handoff is not None:
        reported_handoff["open_questions"] = [*capture_notes, *reported_handoff["open_questions"]]
        if native_source:
            reported_handoff["source"] = native_source
        return reported_handoff
    summary = {
        "objective": f"Observed {host} turn results",
        "current_state": _observed_output(f"Assistant report (unverified): {assistant}") if assistant else "Tool outputs observed; task completion unknown",
        "verifications": results[-8:],
        "risks": [_observed_output(f"Assistant report (unverified): {assistant}")] if assistant else [],
        "open_questions": [*capture_notes, "Task completion and claim support are unknown unless explicitly verified."],
    }
    turn = payload.get("turn_id") or payload.get("executionNum") or native_turn or boundary
    if native_source:
        summary["source"] = native_source
    fingerprint = hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()[:24]
    summary["task_id"] = f"{host}:{turn or fingerprint}"
    if host == "antigravity" and payload.get("conversationId"):
        summary["task_id"] = f"{host}:{payload['conversationId']}:{turn or fingerprint}"
    return summary


def emit(
    root: Optional[Path],
    event: dict[str, Any],
    *,
    root_env: str = "FLOWMORY_ROOT",
) -> int:
    """Emit an event by invoking the central record CLI.

    Returns 0 on success, non-zero otherwise. Prints a short error to
    stderr if the recording path fails — adapters stay non-blocking.
    """

    target_root = root or Path(os.environ.get(root_env) or ".").expanduser()
    payload = json.dumps(event, ensure_ascii=False)
    cmd = [
        sys.executable,
        "-I",
        "-m",
        "flowmory.cli",
        "hub",
        "record",
        payload,
        "--root",
        str(target_root.resolve()),
    ]
    try:
        import subprocess
    except ImportError:
        return 1
    env = dict(os.environ)
    # Hooks are shipped in the installed wheel. Never derive an import path
    # from this helper's source location: on the development machine that
    # location is the iCloud checkout and would break runtime independence.
    python_path = env.get("PYTHONPATH")
    if python_path:
        safe_entries = [
            entry for entry in python_path.split(os.pathsep)
            if "Mobile Documents" not in entry
        ]
        if safe_entries:
            env["PYTHONPATH"] = os.pathsep.join(safe_entries)
        else:
            env.pop("PYTHONPATH", None)
    completed = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if completed.returncode == 0:
        return 0
    sys.stderr.write(
        f"adapter record failed (rc={completed.returncode}): "
        f"{(completed.stderr or completed.stdout).strip()}\n"
    )
    return completed.returncode


@contextmanager
def seen_session_events(root: Path, tool: str):
    """Advance the observer cursor only after a successful pass."""
    path = root / "state" / f"{tool}-session-events.json"
    payload = load_session_json(path)
    seen = set(payload) if isinstance(payload, list) else set()
    yield seen
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(seen)), encoding="utf-8")


def observe_once(seen: set[str], key: str, report: Callable, root: Path, tool: str,
                 workspace: str, session_id: str, **details: Any) -> None:
    """A failed observation must remain eligible for the next watcher pass."""
    if key not in seen:
        report(root, tool=tool, project_path=workspace, session_id=session_id,
               source="watcher-observed", **details)
        seen.add(key)


def native_session(payload: dict, root: Path, tool: str, phase: str, workspace: str | None,
                   session_id: str | None, *, start: bool, end: bool, task: str, label: str) -> str:
    if not workspace or not session_id:
        return ""
    from flowmory import lifecycle

    proof = {"integration": f"{tool}-hook", "event": phase, "session_id": session_id}
    if start:
        result = lifecycle.start(root, tool=tool, project_path=workspace, session_id=session_id,
                                 source="native-hook", host_proof=proof)
        return result.context_markdown or ""
    if end:
        lifecycle.stop(root, tool=tool, project_path=workspace, session_id=session_id, task=task,
                       handoff_summary=structured_handoff(payload), source="native-hook", host_proof=proof)
        return ""
    raise ValueError(f"unsupported {label} hook phase: {phase}")


def load_session_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None


def first_field(payload: Mapping[str, Any], *keys: str) -> str | None:
    """Return the first nonempty string in the host's own precedence order."""
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def root_hint() -> Path:
    return Path(os.environ.get("FLOWMORY_ROOT") or Path.home() / "Library/Application Support/flowmory-runtime/flowmory")


def run_native_payload(
    handler: Callable[..., dict[str, Any]], host: str, root: Path, phase: str,
    *, strip_bom: bool = False, resolve_root: bool = True,
) -> int:
    """Handle host JSON. Each adapter controls its own phases and response format."""
    text = sys.stdin.read() or ""
    try:
        payload = json.loads(text.lstrip("\ufeff") if strip_bom else text)
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        print("{}")
        return 0
    try:
        if resolve_root:
            root = root.expanduser().resolve()
        result = handler(payload, root=root, phase=phase)
        print(json.dumps(result, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"{host} native hook failed: {exc}\n")
        print("{}")
    return 0


def _load_state(stamp: Path) -> dict[str, str]:
    if not stamp.is_file():
        return {}
    try:
        return json.loads(stamp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _digest(path: Path) -> str:
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _first_paragraph(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text.split("\n\n", 1)[0].strip()[:600]


def observe_notes(root: Path, stamp_file: str, notes: Iterable[Path], *, tool: str,
                  tag: str | None = None) -> int:
    """Emit one observation per changed file and retain the host's own cursor."""
    stamp = root / stamp_file
    state = dict(_load_state(stamp))
    rc = 0
    for note in notes:
        digest = _digest(note)
        key = str(note)
        if state.get(key) == digest:
            continue
        state[key] = digest
        rc |= emit(root, {
            "tool": tool,
            "project_path": str(root),
            "event_type": "workflow_observation",
            "task": _first_paragraph(note) or f"updated {note.name}",
            "importance": "project",
            "privacy": "sanitized",
            "source": {"kind": "file-watch", "path": key},
            "files_touched": [key],
            "tags": [tool, tag or note.parent.name],
        })
    stamp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return rc
