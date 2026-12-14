"""Immutable evidence records used by the project-scoped recall layer."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


_WHITESPACE = re.compile(r"\s+")
# Requirements belong to the method, never to the list of observed test results.
WORKFLOW_FIELDS = ("workflow_trigger", "workflow_phases", "workflow_roles",
                   "workflow_preconditions", "workflow_exceptions", "workflow_verification")
_TECHNICAL = re.compile(
    r"`[^`]+`|[^\s;]*[_/\\#][^\s;]*|[^\s;]+\.[^\s;.]+|\b[A-Z][A-Z0-9]{2,}\b"
)


def _text(value: Any) -> str:
    return str(value or "").strip()


def normalize_statement(value: str) -> str:
    """Fold prose case while preserving case-sensitive code names and paths."""
    parts = []
    offset = 0
    for match in _TECHNICAL.finditer(value):
        parts.append(value[offset:match.start()].casefold())
        token = match.group()
        parts.append(token[1:-1] if token.startswith("`") else token)
        offset = match.end()
    parts.append(value[offset:].casefold())
    return _WHITESPACE.sub(" ", "".join(parts).strip())


def _tuple_strings(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple, set)):
        return tuple(_text(item) for item in value if _text(item))
    return (_text(value),) if _text(value) else ()


def event_content_sha256(event: dict[str, Any]) -> str:
    """Hash the canonical event representation used by workflow source records."""
    return hashlib.sha256(
        json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def resolve_processed_event(
    root: Path,
    *,
    event_id: str,
    content_sha256: str,
    owner_id: str,
    project_id: str | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Resolve old event provenance from current admitted evidence, never its old path.

    Event IDs must identify one currently admitted candidate for this owner and
    project. Multiple same-owner candidates are ambiguous even when identical.
    """
    event_id = _text(event_id)
    digest = _text(content_sha256).lower()
    owner_id = _text(owner_id)
    if not event_id or not owner_id or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None

    from flowmory.memory_federation import _admitted_events

    resolved = _admitted_events(root, owner_id=owner_id).get(event_id)
    if resolved is None:
        return None
    path, event = resolved
    if project_id is not None and str(event.get("project_id") or "") != project_id:
        return None
    processed_root = (root / "raw" / "events" / "processed").resolve()
    try:
        resolved_path = path.resolve(strict=True)
        resolved_path.relative_to(processed_root)
        resolved_path.relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    if path.is_symlink():
        return None
    if event_content_sha256(event) != digest:
        return None
    return resolved_path, event


def resolve_workflow_record_sources(
    root: Path,
    record: dict[str, Any],
    *,
    owner_id: str,
    allow_restored_snapshot: bool = False,
) -> tuple[tuple[str, Path], ...] | None:
    """Resolve live sources, rejecting malformed records and empty results."""
    evidence_values = record.get("evidence_ids")
    provenance = record.get("provenance")
    source_records = record.get("source_records")
    if not all(isinstance(value, (list, tuple)) for value in (evidence_values, provenance, source_records)):
        return None
    evidence_ids = [str(value) for value in evidence_values if value]
    provenance_ids = [
        str(source.get("event_id")) for source in provenance
        if isinstance(source, dict) and source.get("event_id")
    ]
    source_rows: dict[str, list[dict[str, Any]]] = {}
    for row in source_records:
        if isinstance(row, dict) and row.get("event_id"):
            source_rows.setdefault(str(row["event_id"]), []).append(row)
    if (not evidence_ids or len(evidence_ids) != len(set(evidence_ids))
            or len(provenance_ids) != len(set(provenance_ids))
            or set(evidence_ids) != set(provenance_ids)
            or set(evidence_ids) != set(source_rows)):
        return None

    from flowmory.memory_federation import _admitted_events
    admitted = _admitted_events(root, owner_id=owner_id, allow_restored_snapshot=allow_restored_snapshot)

    resolved_sources = []
    for event_id in evidence_ids:
        rows = source_rows[event_id]
        if len(rows) != 1:
            return None
        digest = _text(rows[0].get("content_sha256")).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        candidate = admitted.get(event_id)
        if candidate is None:
            continue
        path, event = candidate
        project_id = str(record.get("project_id") or "")
        if project_id and str(event.get("project_id") or "") != project_id:
            return None
        processed_root = (root / "raw" / "events" / "processed").resolve()
        try:
            resolved_path = path.resolve(strict=True)
            resolved_path.relative_to(processed_root)
            resolved_path.relative_to(root.resolve())
        except (OSError, ValueError):
            return None
        if path.is_symlink() or event_content_sha256(event) != digest:
            return None
        resolved_sources.append((event_id, resolved_path))
    return tuple(resolved_sources) or None


@dataclass(frozen=True)
class EvidenceItem:
    fact_id: str
    project_id: str
    fact_type: str
    statement: str
    observed_at: str = ""
    valid_from: str | None = None
    valid_to: str | None = None
    state: str = "unverified"
    source_event_ids: tuple[str, ...] = ()
    source_paths: tuple[str, ...] = ()
    verification: tuple[str, ...] = ()
    confidence: float = 0.5
    supersedes: str | None = None
    retrieval_reasons: tuple[str, ...] = ()
    subject_key: str = ""
    classified_fields: tuple[tuple[str, tuple[str, ...]], ...] = ()
    task_id: str = ""
    session_id: str = ""

    def __post_init__(self) -> None:
        # The CLI reconstructs JSON evidence directly; retain the typed fields.
        if isinstance(self.classified_fields, dict):
            object.__setattr__(self, "classified_fields", tuple(
                (key, _tuple_strings(values)) for key, values in self.classified_fields.items()
            ))

    @property
    def retrieval_text(self) -> str:
        """Search the recorded fields without turning observations into facts."""
        return "\n".join(dict.fromkeys((self.statement, *self.verification,
            *(value for _, values in self.classified_fields for value in values))))

    @property
    def normalized_statement(self) -> str:
        return normalize_statement(self.statement)

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["source_event_ids"] = list(self.source_event_ids)
        data["source_paths"] = list(self.source_paths)
        data["verification"] = list(self.verification)
        data["retrieval_reasons"] = list(self.retrieval_reasons)
        data["classified_fields"] = {key: list(values) for key, values in self.classified_fields}
        return data


@dataclass(frozen=True)
class EvidenceCoverage:
    status: str
    missing: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "missing": list(self.missing),
            "warnings": list(self.warnings),
        }


def _initial_state(payload: dict[str, Any], statement: str) -> str:
    explicit = _text(payload.get("state"))
    if explicit in {"current", "historical", "conflicted", "unverified"}:
        return explicit
    if _expired(payload.get("valid_to")):
        return "historical"
    if statement:
        return "current"
    return "unverified"


def _expired(valid_to: Any) -> bool:
    if not isinstance(valid_to, str) or not valid_to.strip():
        return False
    try:
        deadline = datetime.fromisoformat(valid_to.replace("Z", "+00:00"))
    except ValueError:
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return deadline <= datetime.now(timezone.utc)


def build_evidence_item(
    payload: dict[str, Any],
    *,
    fact_id: str | None = None,
    project_id: str | None = None,
    source_event_id: str | None = None,
    source_path: str | None = None,
    fact_type: str | None = None,
    statement: str | None = None,
) -> EvidenceItem:
    """Build one normalized evidence item from an event or fact dictionary."""

    resolved_statement = _text(statement if statement is not None else payload.get("statement"))
    if not resolved_statement:
        resolved_statement = _text(payload.get("task"))
    decisions = _tuple_strings(payload.get("decisions"))
    changes = _tuple_strings(payload.get("changes"))
    verification = _tuple_strings(payload.get("verification"))
    details = tuple(item for item in (*decisions, *changes) if item)
    if details:
        resolved_statement = "; ".join(dict.fromkeys((resolved_statement, *details)))

    event_id = _text(source_event_id or payload.get("event_id"))
    event_ids = _tuple_strings(payload.get("source_event_ids"))
    if event_id and event_id not in event_ids:
        event_ids = (*event_ids, event_id)
    path = _text(source_path)
    paths = _tuple_strings(payload.get("source_paths"))
    if path and path not in paths:
        paths = (*paths, path)

    resolved_fact_id = _text(fact_id or payload.get("fact_id") or event_id)
    if not resolved_fact_id:
        resolved_fact_id = f"fact-{abs(hash((project_id, resolved_statement)))}"
    resolved_project_id = _text(project_id or payload.get("project_id"))
    resolved_type = _text(fact_type or payload.get("fact_type") or payload.get("event_type"))
    resolved_type = resolved_type or "observation"
    subject_key = _text(
        payload.get("subject_key")
        or payload.get("fact_key")
        or payload.get("subject")
        or payload.get("event_type")
        or resolved_type
    )
    try:
        confidence = float(payload.get("confidence", 0.5))
    except (TypeError, ValueError):
        confidence = 0.5
    confidence = min(max(confidence, 0.0), 1.0)

    return EvidenceItem(
        fact_id=resolved_fact_id,
        project_id=resolved_project_id,
        fact_type=resolved_type,
        statement=resolved_statement,
        observed_at=_text(payload.get("observed_at") or payload.get("timestamp")),
        valid_from=payload.get("valid_from"),
        valid_to=payload.get("valid_to"),
        state=_initial_state(payload, resolved_statement),
        source_event_ids=event_ids,
        source_paths=paths,
        verification=verification,
        confidence=confidence,
        supersedes=_text(payload.get("supersedes")) or None,
        retrieval_reasons=_tuple_strings(payload.get("retrieval_reasons")),
        subject_key=subject_key,
        task_id=_text(payload.get("task_id")),
        session_id=_text(payload.get("session_id")),
        classified_fields=tuple(
            (key, values) for key in (
                "goals", "decisions", "changes", "verification", "risks", "open_questions",
                "steps", "ordered_steps", *WORKFLOW_FIELDS,
            ) if (values := _tuple_strings(payload.get(key) or (
                payload.get("classified_fields", {}).get(key)
                if isinstance(payload.get("classified_fields"), dict) else None
            )))
        ),
    )


def _prefer(left: EvidenceItem, right: EvidenceItem) -> EvidenceItem:
    left_rank = (bool(left.verification), left.confidence, left.observed_at, left.fact_id)
    right_rank = (bool(right.verification), right.confidence, right.observed_at, right.fact_id)
    return left if left_rank >= right_rank else right


def deduplicate_evidence(items: Iterable[EvidenceItem]) -> tuple[EvidenceItem, ...]:
    """Keep one deterministic representative for duplicate evidence."""

    by_key: dict[tuple[str, str, str, str], EvidenceItem] = {}
    for item in items:
        key = (
            item.project_id,
            item.fact_id or item.normalized_statement,
            item.subject_key,
            item.observed_at,
        )
        existing = by_key.get(key)
        by_key[key] = item if existing is None else _prefer(existing, item)
    return tuple(sorted(by_key.values(), key=lambda item: (item.observed_at, item.fact_id)))


def arbitrate_state(items: Iterable[EvidenceItem]) -> tuple[EvidenceItem, ...]:
    """Apply supersession and conflict rules without deleting historical facts."""

    unique = list(deduplicate_evidence(items))
    superseded_ids = {item.supersedes for item in unique if item.supersedes}
    current_groups: dict[tuple[str, str], list[EvidenceItem]] = {}
    for item in unique:
        if item.fact_id in superseded_ids or _expired(item.valid_to):
            continue
        current_groups.setdefault((item.project_id, item.subject_key), []).append(item)

    result: list[EvidenceItem] = []
    for item in unique:
        state = "historical" if item.fact_id in superseded_ids or _expired(item.valid_to) else item.state
        group = current_groups.get((item.project_id, item.subject_key), [])
        statements = {candidate.normalized_statement for candidate in group}
        if len(statements) > 1 and item in group:
            state = "conflicted"
        elif state not in {"conflicted", "unverified", "historical"}:
            state = "current"
        result.append(replace(item, state=state))
    return tuple(sorted(result, key=lambda item: (item.state != "current", -item.confidence, item.fact_id)))


def render_evidence_json(items: Iterable[EvidenceItem]) -> list[dict[str, Any]]:
    return [item.as_dict() for item in items]


def render_coverage_json(coverage: EvidenceCoverage) -> dict[str, Any]:
    return json.loads(json.dumps(coverage.as_dict(), ensure_ascii=False))


__all__ = [
    "EvidenceCoverage",
    "EvidenceItem",
    "arbitrate_state",
    "build_evidence_item",
    "deduplicate_evidence",
    "normalize_statement",
    "render_coverage_json",
    "render_evidence_json",
]
