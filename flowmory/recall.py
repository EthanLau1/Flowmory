"""Project-scoped deterministic recall and evidence packet construction."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from flowmory import cbmem
from flowmory.evidence import (
    WORKFLOW_FIELDS,
    EvidenceCoverage,
    EvidenceItem,
    arbitrate_state,
    build_evidence_item,
    deduplicate_evidence,
    render_evidence_json,
)
from flowmory.project_id import resolve_bound_project
from flowmory.query import _tokenize
from flowmory.project_memory import timestamp_key
from flowmory.user_scope import ensure_user_scope
from flowmory.runtime_lock import runtime_read_locked

if TYPE_CHECKING:
    from flowmory.unified_products import ScopedPublication


@dataclass(frozen=True)
class RecallPlan:
    dimensions: tuple[str, ...]
    checks: tuple[str, ...]
    time_window: tuple[str, str] | None = None
    now: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "dimensions": list(self.dimensions),
            "checks": list(self.checks),
            "time_window": list(self.time_window) if self.time_window else None,
            "now": self.now,
        }


@dataclass(frozen=True)
class RecallPacket:
    question: str
    project_id: str | None
    project_path: str | None
    scope: str
    plan: RecallPlan
    summary: str
    evidence: tuple[EvidenceItem, ...]
    conflicts: tuple[EvidenceItem, ...]
    missing: tuple[str, ...]
    coverage: str
    warnings: tuple[str, ...]
    trace_id: str
    token_estimate: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "project_id": self.project_id,
            "project_path": self.project_path,
            "scope": self.scope,
            "plan": self.plan.as_dict(),
            "summary": self.summary,
            "evidence": render_evidence_json(self.evidence),
            "conflicts": render_evidence_json(self.conflicts),
            "missing": list(self.missing),
            "coverage": self.coverage,
            "warnings": list(self.warnings),
            "trace_id": self.trace_id,
            "token_estimate": self.token_estimate,
        }


def _as_datetime(value: datetime | str | None) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return datetime.now().astimezone()


def _date_window(question: str, now: datetime) -> tuple[str, str] | None:
    q = question.lower()
    today = now.date()
    if "昨天" in q or "yesterday" in q:
        day = today - timedelta(days=1)
        return day.isoformat(), day.isoformat()
    if "上周" in q or "last week" in q:
        end = today - timedelta(days=1)
        return (end - timedelta(days=6)).isoformat(), end.isoformat()
    if "最近" in q or "recent" in q or "last" in q:
        return (today - timedelta(days=7)).isoformat(), today.isoformat()
    if any(word in q for word in ("何时", "什么时候", "日期", "when", "date")):
        return None
    return None


def plan_question(
    question: str,
    *,
    now: datetime | str | None = None,
    timezone_name: str | None = None,
    has_project: bool = True,
    allow_code_diagnostics: bool = True,
) -> RecallPlan:
    """Build a deterministic retrieval plan; no model call is required."""

    del timezone_name  # The caller supplies an aware datetime in the local timezone.
    current = _as_datetime(now)
    q = question.strip().lower()
    dimensions: list[str] = []
    checks: list[str] = ["source-backed evidence", "deduplicate repeated matches"]

    if any(word in q for word in ("现在", "当前", "最新", "现行", "current", "latest")):
        dimensions.append("current_state")
        checks.append("prefer the latest verified state over historical notes")
    if any(word in q for word in ("何时", "什么时候", "日期", "昨天", "上周", "when", "date")):
        dimensions.append("timeline")
        checks.append("anchor relative dates to an exact local date range")
    if any(word in q for word in ("为什么", "决定", "选择", "方案", "decision", "why", "should")):
        dimensions.append("decision")
        checks.append("preserve the decision and its source event")
    if any(word in q for word in ("完成", "验证", "证明", "是否", "verify", "verified")):
        dimensions.append("verification")
        checks.append("require explicit verification evidence")
    if any(word in q for word in ("冲突", "矛盾", "不同说法", "conflict", "contradiction")):
        dimensions.append("conflict")
        checks.append("surface competing current facts")
    if any(word in q for word in ("跨项目", "多个项目", "共同", "across", "projects")):
        dimensions.append("cross_project")
        checks.append("separate project-local facts from global patterns")
    if allow_code_diagnostics and any(word in q for word in ("代码", "文件", "函数", "调用链", "code", "file", "symbol")):
        dimensions.append("code")
        checks.append("use CBMEM only for code evidence")
    if has_project:
        dimensions.append("project")
        checks.append("filter all project evidence by stable project id")

    unique_dimensions = tuple(dict.fromkeys(dimensions))
    return RecallPlan(
        dimensions=unique_dimensions,
        checks=tuple(checks),
        time_window=_date_window(q, current),
        now=current.isoformat(timespec="seconds"),
    )


def _load_events(root: Path, project_id: str | None, *, include_cross_project: bool) -> list[dict[str, Any]]:
    owner = ensure_user_scope(root, create=False)
    from flowmory.memory_federation import _admitted_events

    events: list[dict[str, Any]] = []
    for path, payload in _admitted_events(root, owner_id=owner).values():
        payload = dict(payload)
        event_project = str(payload.get("project_id") or "")
        importance = str(payload.get("importance") or "project")
        if project_id and event_project != project_id:
            if not (include_cross_project and importance in {"cross_project", "global"}):
                continue
        elif not project_id and importance not in {"cross_project", "global"}:
            continue
        payload["source_paths"] = [str(path.relative_to(root))]
        events.append(payload)
    return events


def _event_items(events: Iterable[dict[str, Any]]) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    for event in events:
        payload = dict(event)
        payload["fact_type"] = payload.get("fact_type") or payload.get("event_type") or "observation"
        payload["subject_key"] = payload.get("subject_key") or payload.get("fact_key") or payload.get("event_id")
        item = build_evidence_item(payload)
        reasons = list(item.retrieval_reasons) + ["event_source"]
        if any("capture incomplete" in str(event.get(key) or "").casefold()
               for key in ("verification", "open_questions", "risks")):
            reasons.append("capture_incomplete")
        items.append(replace(item, retrieval_reasons=tuple(reasons)))
    return items


def _matches_time(item: EvidenceItem, window: tuple[str, str] | None) -> bool:
    if not window:
        return True
    try:
        day = datetime.fromisoformat(item.observed_at.replace("Z", "+00:00")).date().isoformat()
    except (TypeError, ValueError):
        return False
    return window[0] <= day <= window[1]


def _workflow_items(root: Path, project_id: str | None) -> list[EvidenceItem]:
    """Read the published view through its existing source-withdrawal checks."""
    from flowmory.evidence import resolve_workflow_record_sources
    from flowmory.memory_federation import load_published_memory

    owner_id = ensure_user_scope(root, create=False)
    items = []
    for record in load_published_memory(root, limit=None).get("claims", []):
        if record.get("kind") != "workflow_record" or record.get("project_id") != project_id:
            continue
        resolved_sources = resolve_workflow_record_sources(root, record, owner_id=owner_id)
        if not resolved_sources:
            continue
        source_paths = [str(path.relative_to(root.resolve())) for _, path in resolved_sources]
        # Event timestamps are authoritative; publication time is not work time.
        timestamps = [source.get("timestamp", "") for source in record.get("source_records", [])]
        items.append(build_evidence_item({
            **record, "fact_id": record["claim_id"], "fact_type": "workflow_record",
            "statement": record.get("goal", ""), "state": "current",
            "source_event_ids": record.get("evidence_ids", []), "source_paths": source_paths,
            "observed_at": max(timestamps, key=timestamp_key, default=""), "subject_key": record["record_id"],
            "retrieval_reasons": ["published_workflow_record", "recorded_work_not_inferred_policy"],
        }))
    return items


def _technical_term(token: str) -> bool:
    return bool(re.search(r"[_/.]", token) or (
        "-" in token and re.search(r"[A-Z0-9]", token)
        and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", token)
    ))


def _query_terms(question: str) -> tuple[str, ...]:
    # Reuse ordinary bilingual tokenization, retaining paths/env identifiers.
    pattern = r"/[-\w./]+|\w+(?:[_./]\w+)+|[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+"
    identifiers = [token for token in re.findall(pattern, question) if _technical_term(token)]
    prose = re.sub(pattern, lambda match: " " if _technical_term(match[0]) else match[0], question)
    return tuple(dict.fromkeys((*identifiers, *_tokenize(prose))))


def _matching_terms(item: EvidenceItem, question: str) -> set[str]:
    found = set()
    text = item.retrieval_text
    for token in _query_terms(question):
        if _technical_term(token):
            matches = re.search(r"(?<![\w./-])" + re.escape(token) + r"(?![\w./-])", text)
        elif re.search(r"[\u4e00-\u9fff]", token):
            matches = token in text.casefold()
        else:
            matches = re.search(r"(?<!\w)" + re.escape(token) + r"(?!\w)", text, re.I)
        if matches:
            found.add(token)
    return found


def _fold_source_projections(items: Iterable[EvidenceItem]) -> list[EvidenceItem]:
    """One slot for a raw source and its faithful published projection."""
    groups: dict[tuple[str, tuple[str, ...]], list[EvidenceItem]] = {}
    for item in items:
        key = (item.project_id, tuple(sorted(item.source_event_ids)) or (item.fact_id,))
        groups.setdefault(key, []).append(item)
    result = []
    for group in groups.values():
        projection = next((item for item in group if item.fact_type == "workflow_record"), None)
        raw = [item for item in group if item.fact_type != "workflow_record"]
        if projection is None or not raw:
            result.extend(group)
            continue
        fields: dict[str, list[str]] = {}
        for item in group:
            for field, values in item.classified_fields:
                fields.setdefault(field, []).extend(values)
        # Source lifecycle is authoritative; the published record is a view.
        source = raw[0]
        result.append(replace(
            projection, state=source.state, supersedes=source.supersedes,
            source_paths=tuple(sorted({path for item in group for path in item.source_paths})),
            verification=tuple(dict.fromkeys(value for item in group for value in item.verification)),
            classified_fields=tuple((field, tuple(dict.fromkeys(values))) for field, values in fields.items()),
            retrieval_reasons=tuple(dict.fromkeys(reason for item in group for reason in item.retrieval_reasons)),
        ))
    return result


def _matches_question(item: EvidenceItem, question: str) -> bool:
    terms = _query_terms(question)
    found = _matching_terms(item, question)
    # A requested case-sensitive name may not be substituted by prose matches.
    return bool(found) and all(token in found for token in terms if _technical_term(token))


def _cbmem_items(project_path: str, question: str, project_id: str) -> tuple[list[EvidenceItem], str | None]:
    try:
        result = cbmem.search(Path(project_path), question, limit=6)
    except Exception as exc:  # noqa: BLE001 - code memory is an optional source
        return [], f"CBMEM unavailable: {exc}"
    if not result.ok:
        return [], f"CBMEM search failed: {result.stderr[-300:]}"
    try:
        content = json.dumps(result.json(), ensure_ascii=False)
    except (ValueError, TypeError):
        content = result.stdout.strip()
    if not content:
        return [], "CBMEM returned no code evidence"
    if len(content.encode('utf-8')) > 4000:
        return [], "CBMEM evidence exceeds the excerpt budget. Inspect the complete source."
    return [
        build_evidence_item(
            {
                "fact_id": f"cbmem-{uuid.uuid4()}",
                "project_id": project_id,
                "fact_type": "code",
                "statement": content,
                "source_paths": ["CBMEM"],
                "verification": ["CBMEM query returned successfully"],
                "subject_key": "code-query",
            }
        )
    ], None


def _coverage(
    plan: RecallPlan,
    items: tuple[EvidenceItem, ...],
    *,
    project_id: str | None,
    warnings: list[str],
    question: str = "",
    requires_project: bool = True,
) -> EvidenceCoverage:
    missing: list[str] = []
    if requires_project and project_id is None:
        missing.append("project identity")
    if not items:
        missing.append("source-backed evidence")
    if any("capture_incomplete" in item.retrieval_reasons for item in items):
        missing.append("complete source capture")
    if question and items:
        groups: dict[tuple[str, ...], set[str]] = {}
        for item in items:
            if "conflict" in plan.dimensions and item.state == "conflicted":
                key = (item.project_id, "conflict", item.subject_key)
            elif item.task_id:
                key = (item.project_id, item.session_id, item.task_id)
            else:
                key = (item.project_id, "source", *(item.source_event_ids or (item.fact_id,)))
            groups.setdefault(key, set()).update(_matching_terms(item, question))
            if "conflict" in plan.dimensions and item.state == "conflicted":
                groups[key].update(_tokenize("状态冲突 conflict contradiction"))
        if not any(set(_query_terms(question)) <= found for found in groups.values()):
            missing.append("query terms not covered within one recorded task or source")
    if "timeline" in plan.dimensions and plan.time_window and not any(
        _matches_time(item, plan.time_window) for item in items
    ):
        missing.append("timeline evidence in requested range")
    if "current_state" in plan.dimensions and not any(item.state == "current" for item in items):
        missing.append("current state")
    if "verification" in plan.dimensions and not any(item.verification for item in items):
        missing.append("explicit verification")
    if "conflict" in plan.dimensions and not any(item.state == "conflicted" for item in items):
        warnings.append("No conflict found in the selected evidence; absence is not proof of consistency.")
    if missing and not items:
        status = "insufficient"
    elif missing:
        status = "partial"
    else:
        status = "complete"
    return EvidenceCoverage(status=status, missing=tuple(dict.fromkeys(missing)), warnings=tuple(warnings))


@runtime_read_locked
def build_recall_packet(
    root: Path,
    question: str,
    *,
    project_path: str | None = None,
    limit: int = 6,
    mode: str = "compact",
    now: datetime | str | None = None,
) -> RecallPacket:
    """Inspect admitted evidence for explicit evaluation/diagnostic callers.

    Product recall uses `memory_api.recall` and its verified publication.
    """

    root = root.resolve()
    resolution = resolve_bound_project(root, project_path) if project_path else None
    project_id = resolution.project_id if resolution else None
    scope = "project" if project_id else "global-only"
    plan = plan_question(question, now=now, has_project=bool(project_id))
    warnings: list[str] = []
    if not project_id:
        warnings.append("Project could not be resolved; returning global-only evidence.")
    events = _load_events(
        root,
        project_id,
        include_cross_project="cross_project" in plan.dimensions,
    )
    # Resolve lifecycle before filtering: a query for old wording must not
    # hide the newer supersession evidence and revive the old fact as current.
    items = list(arbitrate_state(deduplicate_evidence(
        _event_items(events) + _workflow_items(root, project_id)
    )))
    historical_sources = {
        event_id for item in items if item.fact_type != "workflow_record" and item.state == "historical"
        for event_id in item.source_event_ids
    }
    # A record containing history is still useful, but cannot support all of
    # its values as current. Keep the newer raw facts independently current.
    items = [replace(item, state="historical", retrieval_reasons=(
        *item.retrieval_reasons, "contains_historical_sources",
    )) if item.fact_type == "workflow_record" and historical_sources.intersection(item.source_event_ids)
        else item for item in items]
    items = _matching_evidence(items, question, plan)
    if "code" in plan.dimensions and project_path and project_id:
        code_items, warning = _cbmem_items(project_path, question, project_id)
        items.extend(code_items)
        if warning:
            warnings.append(warning)

    return _recall_packet(_fold_source_projections(items), question, project_id=project_id,
                          project_path=project_path, scope=scope, plan=plan, mode=mode,
                          limit=limit, warnings=warnings)


def _matching_evidence(items: list[EvidenceItem], question: str, plan: RecallPlan) -> list[EvidenceItem]:
    if plan.time_window:
        items = [item for item in items if _matches_time(item, plan.time_window)]
    matched = [item for item in items if _matches_question(item, question)]
    phrase = " ".join(question.split())
    exact = [item for item in matched if phrase and re.search(
        r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", item.retrieval_text, re.I)]
    if not exact:
        return matched
    subjects = {(item.project_id, item.subject_key) for item in exact}
    return [item for item in items if item in exact or (item.state == "conflicted"
            and (item.project_id, item.subject_key) in subjects)]


def _recall_packet(items: list[EvidenceItem], question: str, *, project_id: str | None,
                   project_path: str | None, scope: str, plan: RecallPlan, mode: str, limit: int,
                   warnings: list[str], requires_project: bool = True) -> RecallPacket:
    ledger = tuple(sorted(items, key=lambda item: (
        -len(_matching_terms(item, question)), item.state != "current", item.fact_id,
    )))
    if mode == "compact":
        ledger = ledger[:limit]
    else:
        ledger = ledger[: max(limit, 12)]
    conflicts = tuple(item for item in ledger if item.state == "conflicted")
    coverage = _coverage(plan, ledger, project_id=project_id, warnings=warnings, question=question,
                         requires_project=requires_project)
    warnings.extend(coverage.warnings)
    summary_items = [item.statement for item in ledger[:3] if item.statement]
    summary = "；".join(summary_items)
    if not summary:
        summary = "No source-backed evidence found."
    trace_id = str(uuid.uuid4())
    packet_data = {
        "question": question,
        "project_id": project_id,
        "scope": scope,
        "plan": plan.as_dict(),
        "evidence": render_evidence_json(ledger),
    }
    token_estimate = max(1, len(json.dumps(packet_data, ensure_ascii=False)) // 4)
    return RecallPacket(
        question=question,
        project_id=project_id,
        project_path=project_path,
        scope=scope,
        plan=plan,
        summary=summary,
        evidence=tuple(ledger),
        conflicts=conflicts,
        missing=coverage.missing,
        coverage=coverage.status,
        warnings=tuple(dict.fromkeys(warnings)),
        trace_id=trace_id,
        token_estimate=token_estimate,
    )


def published_recall_packet(snapshot: ScopedPublication | None, question: str, *,
                            project_path: str | None, scope: str, mode: str, limit: int,
                            warnings: list[str]) -> RecallPacket:
    """Rank only the already-authorized entries of one committed product."""
    from flowmory.federation_resolve import claim_delivery_role, claim_evidence_kind
    from flowmory.privacy import redact_text, redact_value

    plan = plan_question(question, has_project=scope == 'project', allow_code_diagnostics=False)
    items = []
    for claim in snapshot.claims if snapshot else ():
        label = claim_evidence_kind(claim)
        history = claim.get('authority') == 'restored-history' or claim_delivery_role(claim) == 'history'
        state = ('historical' if history else 'conflicted' if claim['status'] == 'conflicted'
                 else 'unverified' if label == 'observation' else 'current')
        if claim.get('decision_state') in {'unresolved', 'incomplete', 'conflicted'}:
            state = 'conflicted'
        origins = [origin for origin in claim.get('provenance') or [] if isinstance(origin, dict)] or [claim]
        event_ids = list(dict.fromkeys([*(claim.get('event_ids') or []), *(claim.get('evidence_ids') or []),
                         *(origin['event_id'] for origin in origins if origin.get('event_id'))]))
        identity_path = f"{snapshot.release_id}#{claim['claim_id']}"
        paths = list(dict.fromkeys([*(origin['source_path'] for origin in origins if origin.get('source_path')),
                                    identity_path]))
        if not paths[:-1] and claim.get('source_path'):
            paths.insert(0, claim['source_path'])
        project = claim.get('project_id') or ''
        if not project and isinstance(claim.get('scope'), list):
            project = snapshot.project_id or (claim['scope'][0] if len(claim['scope']) == 1 else '')
        fact_id = event_ids[0] if claim.get('kind') == 'project-memory' and len(event_ids) == 1 else claim['claim_id']
        item = redact_value({key: claim[key] for key in (
            'statement', 'valid_from', 'valid_to', 'goals', 'decisions', 'changes',
            'verification', 'risks', 'open_questions', 'task_id', 'confidence', *WORKFLOW_FIELDS,
        ) if key in claim})
        item.update(redact_value({'fact_id': fact_id, 'fact_type': claim.get('event_type') or claim.get('kind') or label,
            'project_id': project, 'state': state, 'source_event_ids': event_ids, 'source_paths': paths,
            'steps': claim.get('steps') or claim.get('workflow_steps'),
            'observed_at': claim.get('observed_at') or claim.get('source_event_timestamp') or '',
            'subject_key': claim.get('subject_key') or claim.get('subject') or claim['claim_id'],
            'retrieval_reasons': ['verified_publication', label, 'historical_reference' if history else 'scoped_entry'],
        }))
        # This comes from published lineage, not the authentication session.
        if isinstance(session := claim.get('session_id'), str):
            item['session_id'] = redact_text(session)[0]
        items.append(build_evidence_item(item))
    if snapshot and snapshot.central_text:
        items.append(build_evidence_item({
            'fact_id': 'rules/central-contract', 'fact_type': 'rule', 'state': 'current',
            'statement': redact_text(snapshot.central_text)[0],
            'source_paths': [snapshot.release_id + '#rules/central-contract'],
            'retrieval_reasons': ['verified_publication'],
        }))
    return _recall_packet(_matching_evidence(items, question, plan), question,
                          project_id=snapshot.project_id if snapshot else None,
                          project_path=project_path, scope=scope,
                          plan=plan, mode=mode, limit=limit, warnings=warnings,
                          requires_project=scope == 'project')


def render_recall_packet(packet: RecallPacket | dict[str, Any]) -> str:
    if isinstance(packet, RecallPacket):
        packet = vars(packet)
    lines = [
        "# Recall Packet",
        "",
        f"- Scope: {packet['scope']}",
        f"- Project: {packet.get('project_id') or 'global-only'}",
        f"- Coverage: {packet['coverage']}",
        f"- Token estimate: {packet['token_estimate']}",
        "",
        "## Summary",
        packet['summary'],
        "",
        "## Evidence",
    ]
    if packet['evidence']:
        for row in packet['evidence']:
            item = EvidenceItem(**row) if isinstance(row, dict) else row
            lines.append(
                f"- [{item.state}] {item.statement} | source={','.join(item.source_paths) or 'unknown'}"
            )
            if item.task_id or item.session_id:
                lines.append(f"  - task_id: {item.task_id or 'unknown'} | session_id: {item.session_id or 'unknown'}")
            for field, values in item.classified_fields:
                lines.extend(f"  - {field}: {value}" for value in values)
    else:
        lines.append("- No source-backed evidence found.")
    if packet.get('missing'):
        lines.extend(["", "## Missing", *[f"- {item}" for item in packet['missing']]])
    if packet.get('warnings'):
        lines.extend(["", "## Warnings", *[f"- {item}" for item in packet['warnings']]])
    return "\n".join(lines) + "\n"


__all__ = [
    "RecallPacket",
    "RecallPlan",
    "build_recall_packet",
    "plan_question",
    "render_recall_packet",
]
