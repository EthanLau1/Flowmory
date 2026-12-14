"""Handoff service: cross-tool task identity and state.

Each project carries at most one *active* handoff. A new handoff must declare
the id of the handoff it supersedes; legacy (pre-supersedes) writes are
rejected. Closed handoffs stay in storage for audit; the active pointer is
updated atomically.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from flowmory.privacy import redact_text
from flowmory.runtime_lock import runtime_locked


HANDOFFS_DIR = Path("state/handoffs")
ACTIVE_POINTER = "active.json"
MAX_HANDOFF_TEXT_CHARS = 480
MAX_HANDOFF_ITEMS = 8
MAX_HANDOFF_ITEM_CHARS = 240


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class HandoffPacket:
    handoff_id: str
    project_id: str
    task_id: str
    objective: str
    current_state: str
    decisions: tuple[str, ...] = ()
    changes: tuple[str, ...] = ()
    verifications: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    next_action: str = ""
    continuation_ref: str = ""
    source_tool: str = ""
    evidence_ids: tuple[str, ...] = ()
    created_at: str = ""
    supersedes: str | None = None
    closed_at: str | None = None
    schema_version: int = 2
    task_identity: str = "explicit"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "HandoffPacket":
        existing_id = str(payload.get("handoff_id") or "").strip()
        return cls(
            handoff_id=existing_id or uuid.uuid4().hex,
            project_id=str(payload.get("project_id") or ""),
            task_id=str(payload.get("task_id") or ""),
            objective=str(payload.get("objective") or ""),
            current_state=str(payload.get("current_state") or ""),
            decisions=tuple(payload.get("decisions") or ()),
            changes=tuple(payload.get("changes") or ()),
            verifications=tuple(payload.get("verifications") or ()),
            risks=tuple(payload.get("risks") or ()),
            open_questions=tuple(payload.get("open_questions") or ()),
            next_action=str(payload.get("next_action") or ""),
            continuation_ref=str(payload.get("continuation_ref") or ""),
            source_tool=str(payload.get("source_tool") or ""),
            evidence_ids=tuple(payload.get("evidence_ids") or ()),
            created_at=str(payload.get("created_at") or _now()),
            supersedes=payload.get("supersedes"),
            closed_at=payload.get("closed_at"),
            schema_version=int(payload.get("schema_version") or 2),
            task_identity=str(payload.get("task_identity") or "explicit"),
        )


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)[0]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, Mapping):
        return {key: _redact_value(item) for key, item in value.items()}
    return value


def reject_sensitive_handoff(value: Any) -> None:
    """Reject complete input before truncation or persistence."""
    # Scan structured key/value pairs too: an API key supplied as JSON need
    # not repeat its field name inside the value to match the privacy rules.
    structured_secret = isinstance(value, Mapping) and redact_text(
        json.dumps(dict(value), ensure_ascii=False, default=str)
    )[1]
    if _redact_value(value) != value or structured_secret:
        raise ValueError("handoff privacy check rejected sensitive content")


def _safe_packet(packet: HandoffPacket) -> HandoffPacket:
    return replace(packet, **{key: _redact_value(value) for key, value in asdict(packet).items()})


def _handoffs_dir(root: Path) -> Path:
    return root / HANDOFFS_DIR


def _active_path(root: Path, *, project_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in project_id)
    return _handoffs_dir(root) / f"active-{safe}.json"


def _check_active_privacy(root: Path, project_id: str) -> None:
    path = _active_path(root, project_id=project_id)
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("handoff active record cannot be safely updated") from exc
        reject_sensitive_handoff(payload)


def _bounded_text(value: Any, *, field: str, required: bool = False) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError(f"{field} must be a string")
    if required and not text:
        raise ValueError(f"{field} is required")
    if len(text) > MAX_HANDOFF_TEXT_CHARS:
        raise ValueError(f"{field} exceeds {MAX_HANDOFF_TEXT_CHARS} characters")
    return text


def _bounded_items(values: Iterable[str], *, field: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field} must be a list of strings")
    items = tuple(values)
    if len(items) > MAX_HANDOFF_ITEMS:
        raise ValueError(f"{field} exceeds {MAX_HANDOFF_ITEMS} items")
    result: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"{field} items must be strings")
        text = item.strip()
        if len(text) > MAX_HANDOFF_ITEM_CHARS:
            raise ValueError(
                f"{field} item exceeds {MAX_HANDOFF_ITEM_CHARS} characters"
            )
        if text:
            result.append(text)
    return tuple(result)


def _summary_items(
    summary: Mapping[str, Any], key: str, *aliases: str
) -> tuple[str, ...]:
    present_key = key
    value = summary.get(key)
    if value is None:
        for alias in aliases:
            if summary.get(alias) is not None:
                present_key = alias
                value = summary[alias]
                break
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{present_key} must be a list of strings")
    return _bounded_items(value, field=present_key)


def load_active(root: Path, *, project_id: str) -> HandoffPacket | None:
    path = _active_path(root, project_id=project_id)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("project_id") != project_id:
        return None
    return _safe_packet(HandoffPacket.from_dict(payload))


def list_handoffs(root: Path, *, project_id: str | None = None) -> tuple[HandoffPacket, ...]:
    base = _handoffs_dir(root)
    if not base.is_dir():
        return ()
    out: list[HandoffPacket] = []
    for path in sorted(base.glob("*.json")):
        if path.name == ACTIVE_POINTER or path.name.startswith("active-"):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        packet = _safe_packet(HandoffPacket.from_dict(payload))
        if project_id is not None and packet.project_id != project_id:
            continue
        out.append(packet)
    return tuple(out)


@runtime_locked
def create_handoff(
    root: Path,
    *,
    project_id: str,
    task_id: str,
    objective: str,
    current_state: str,
    source_tool: str,
    supersedes: str | None = None,
    decisions: Iterable[str] = (),
    changes: Iterable[str] = (),
    verifications: Iterable[str] = (),
    risks: Iterable[str] = (),
    open_questions: Iterable[str] = (),
    next_action: str = "",
    continuation_ref: str = "",
    evidence_ids: Iterable[str] = (),
    task_identity: str = "explicit",
) -> HandoffPacket:
    """Create and persist a new handoff for ``project_id``.

    The active pointer is updated atomically. ``supersedes`` is enforced: if it
    is set, the existing active handoff (if any) must carry that id; otherwise
    the call is rejected as a stale write.
    """

    reject_sensitive_handoff((project_id, task_id, objective, current_state, source_tool,
                              next_action, continuation_ref, supersedes, task_identity))
    if task_identity not in {"explicit", "unscoped"}:
        raise ValueError("invalid task identity")

    project_id = _bounded_text(project_id, field="project_id", required=True)
    task_id = _bounded_text(task_id, field="task_id", required=True)
    objective = _bounded_text(objective, field="objective")
    current_state = _bounded_text(current_state, field="current_state")
    source_tool = _bounded_text(source_tool, field="source_tool", required=True)
    next_action = _bounded_text(next_action, field="next_action")
    continuation_ref = _bounded_text(continuation_ref, field="continuation_ref")
    decisions = _bounded_items(decisions, field="decisions")
    changes = _bounded_items(changes, field="changes")
    verifications = _bounded_items(verifications, field="verifications")
    risks = _bounded_items(risks, field="risks")
    open_questions = _bounded_items(open_questions, field="open_questions")
    evidence_ids = _bounded_items(evidence_ids, field="evidence_ids")
    reject_sensitive_handoff((decisions, changes, verifications, risks, open_questions, evidence_ids))
    supersedes = _bounded_text(supersedes, field="supersedes") or None
    _check_active_privacy(root, project_id)
    current = load_active(root, project_id=project_id)
    if current is not None and supersedes != current.handoff_id:
        raise ValueError(
            f"supersedes must match active handoff {current.handoff_id}; "
            f"got {supersedes or 'missing'}"
        )
    if current is None and supersedes is not None:
        raise ValueError(f"cannot supersede missing active handoff: {supersedes}")
    packet = HandoffPacket(
        handoff_id=uuid.uuid4().hex,
        project_id=project_id,
        task_id=task_id,
        objective=objective,
        current_state=current_state,
        decisions=tuple(decisions),
        changes=tuple(changes),
        verifications=tuple(verifications),
        risks=tuple(risks),
        open_questions=tuple(open_questions),
        next_action=next_action,
        continuation_ref=continuation_ref,
        source_tool=source_tool,
        evidence_ids=tuple(evidence_ids),
        created_at=_now(),
        supersedes=supersedes,
        task_identity=task_identity,
    )

    base = _handoffs_dir(root)
    base.mkdir(parents=True, exist_ok=True)
    _atomic_write(base / f"{packet.handoff_id}.json", packet.to_dict())
    _write_active(root, packet)
    return packet


@runtime_locked
def create_handoff_from_summary(
    root: Path,
    *,
    project_id: str,
    source_tool: str,
    summary: Mapping[str, Any],
    evidence_id: str,
    task_id: str | None = None,
    unscoped: bool = False,
) -> HandoffPacket:
    """Create a handoff from bounded structured stop data only.

    Raw prompts or transcripts are deliberately not accepted. When an active
    handoff exists for the same task, this performs a compare-and-swap by
    superseding that exact packet. A different active task is never overwritten
    by a stale session stop.
    """

    if not isinstance(summary, Mapping):
        raise ValueError("handoff summary must be an object")
    reject_sensitive_handoff(summary)
    resolved_task_id = task_id or summary.get("task_id")
    resolved_task_id = _bounded_text(resolved_task_id, field="task_id", required=True)
    current = load_active(root, project_id=project_id)
    if current is not None and unscoped and current.task_identity != "unscoped":
        raise ValueError("active handoff belongs to a different task")
    if current is not None and current.task_id != resolved_task_id and not (
        unscoped and current.task_identity == "unscoped"
    ):
        raise ValueError("active handoff belongs to a different task")
    supersedes = summary.get("supersedes")
    if current is not None:
        supersedes = supersedes or current.handoff_id
    evidence = [str(evidence_id)] if str(evidence_id).strip() else []
    evidence.extend(_summary_items(summary, "evidence_ids"))
    return create_handoff(
        root,
        project_id=project_id,
        task_id=resolved_task_id,
        objective=summary.get("objective", ""),
        current_state=summary.get("current_state", ""),
        decisions=_summary_items(summary, "decisions"),
        changes=_summary_items(summary, "changes"),
        verifications=_summary_items(summary, "verifications", "verification"),
        risks=_summary_items(summary, "risks"),
        open_questions=_summary_items(summary, "open_questions"),
        next_action=summary.get("next_action", ""),
        continuation_ref=summary.get("continuation_ref", ""),
        source_tool=source_tool,
        evidence_ids=evidence,
        supersedes=supersedes,
        task_identity="unscoped" if unscoped else "explicit",
    )


@runtime_locked
def append_handoff_evidence(
    root: Path, *, handoff_id: str, evidence_ids: Iterable[str]
) -> HandoffPacket:
    """Append bounded evidence links to an active handoff atomically."""

    reject_sensitive_handoff(handoff_id)
    path = _handoffs_dir(root) / f"{handoff_id}.json"
    if not path.is_file():
        raise FileNotFoundError(handoff_id)
    payload = json.loads(path.read_text(encoding="utf-8"))
    reject_sensitive_handoff(payload)
    packet = HandoffPacket.from_dict(payload)
    _check_active_privacy(root, packet.project_id)
    if packet.closed_at:
        raise ValueError("cannot append evidence to a closed handoff")
    additions = _bounded_items(evidence_ids, field="evidence_ids")
    reject_sensitive_handoff(additions)
    merged = _bounded_items(
        tuple(dict.fromkeys((*packet.evidence_ids, *additions))),
        field="evidence_ids",
    )
    updated = HandoffPacket.from_dict({**payload, "evidence_ids": merged})
    _atomic_write(path, updated.to_dict())
    active = load_active(root, project_id=updated.project_id)
    if active and active.handoff_id == handoff_id:
        _write_active(root, updated)
    return _safe_packet(updated)


def _write_active(root: Path, packet: HandoffPacket) -> None:
    target = _active_path(root, project_id=packet.project_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, packet.to_dict())


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


@runtime_locked
def ack_handoff(root: Path, *, handoff_id: str, target_tool: str) -> HandoffPacket:
    """Record that ``target_tool`` read this handoff.

    The ack is appended to the packet's ``verifications`` and the file is
    rewritten. The active pointer is unchanged.
    """

    reject_sensitive_handoff((handoff_id, target_tool))
    path = _handoffs_dir(root) / f"{handoff_id}.json"
    if not path.is_file():
        raise FileNotFoundError(handoff_id)
    payload = json.loads(path.read_text(encoding="utf-8"))
    reject_sensitive_handoff(payload)
    packet = HandoffPacket.from_dict(payload)
    _check_active_privacy(root, packet.project_id)
    already_acknowledged = any(
        item.startswith(f"ack:{target_tool}@") for item in packet.verifications
    )
    if not already_acknowledged:
        stamp = f"ack:{target_tool}@{_now()}"
        packet = HandoffPacket.from_dict(
            {**payload, "verifications": [*packet.verifications, stamp]}
        )
    _atomic_write(path, packet.to_dict())
    if (active := load_active(root, project_id=packet.project_id)) and active.handoff_id == handoff_id:
        _write_active(root, packet)
    return _safe_packet(packet)


@runtime_locked
def close_handoff(root: Path, *, handoff_id: str) -> HandoffPacket:
    """Close a handoff: the active pointer is cleared and the packet is sealed.

    Closed handoffs remain in storage for audit. The active pointer is removed
    when a new handoff supersedes this one; explicit close only stamps the
    close time.
    """

    reject_sensitive_handoff(handoff_id)
    path = _handoffs_dir(root) / f"{handoff_id}.json"
    if not path.is_file():
        raise FileNotFoundError(handoff_id)
    payload = json.loads(path.read_text(encoding="utf-8"))
    reject_sensitive_handoff(payload)
    _check_active_privacy(root, str(payload.get("project_id") or ""))
    packet = HandoffPacket.from_dict({**payload, "closed_at": _now()})
    _atomic_write(path, packet.to_dict())
    active_path = _active_path(root, project_id=packet.project_id)
    if active_path.is_file():
        try:
            current = json.loads(active_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            current = None
        if isinstance(current, dict) and current.get("handoff_id") == handoff_id:
            active_path.unlink()
    return _safe_packet(packet)


def render_handoff_markdown(packet: HandoffPacket) -> str:
    packet = _safe_packet(packet)
    lines = [
        f"# Handoff {packet.handoff_id}",
        "",
        f"- Project: `{packet.project_id}`",
        f"- Task: `{packet.task_id}`",
        f"- Source tool: `{packet.source_tool}`",
        f"- Created: {packet.created_at}",
    ]
    if packet.continuation_ref:
        lines.append(f"- Continuation reference: `{packet.continuation_ref}`")
    if packet.supersedes:
        lines.append(f"- Supersedes: `{packet.supersedes}`")
    if packet.closed_at:
        lines.append(f"- Closed: {packet.closed_at}")
    if packet.objective:
        lines += ["", "## Objective", "", packet.objective]
    if packet.current_state:
        lines += ["", "## Current state", "", packet.current_state]
    for header, items in (
        ("Decisions", packet.decisions),
        ("Changes", packet.changes),
        ("Verifications", packet.verifications),
        ("Risks", packet.risks),
        ("Open questions", packet.open_questions),
    ):
        if not items:
            continue
        lines += ["", f"## {header}", ""]
        lines.extend(f"- {item}" for item in items)
    if packet.next_action:
        lines += ["", "## Next action", "", packet.next_action]
    if packet.evidence_ids:
        lines += ["", "## Evidence IDs", ""]
        lines.extend(f"- `{eid}`" for eid in packet.evidence_ids)
    return "\n".join(lines) + "\n"


__all__ = [
    "ACTIVE_POINTER",
    "HANDOFFS_DIR",
    "HandoffPacket",
    "ack_handoff",
    "append_handoff_evidence",
    "close_handoff",
    "create_handoff",
    "create_handoff_from_summary",
    "list_handoffs",
    "load_active",
    "render_handoff_markdown",
]
