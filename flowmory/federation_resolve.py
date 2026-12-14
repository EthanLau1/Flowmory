"""Pure deterministic claim resolution, ported from LLM-WorkMem 2026-11-16.

Copyright (c) 2026 Xuan Guo. Distributed under the repository MIT license.
Upstream federation_resolve.py SHA-256: 1b7e3aacb4ba879f7bbee82ce025b67cadc4ebd756db34269040d04297e7643f.

The caller owns capture approval, scope binding, source hashes and verification.
This module never reads source bodies or host state. ``source_role`` and
``source_format`` must come from verified capture metadata, never frontmatter.
Missing or unknown capture roles remain observations until recaptured. Native
Codex V2 history formats retain their history role even without a source path.
"""

from __future__ import annotations

import json
import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_HARD_CONSTRAINT_TYPES = frozenset({"constraint", "policy", "requirement", "security-rule"})
_HARD_CONSTRAINT_PREFIX = re.compile(
    r"^(?:always\b|must\b|never\b|do not\b|必须|禁止|不得|始终|务必|严禁)", re.I,
)


def _hard_constraint(row: dict, *, include_statement: bool = True) -> bool:
    metadata = row.get("source_metadata") or {}
    declared_type = str(metadata.get("type") or "").strip().casefold()
    return (row.get("kind") == "constraint" or row.get("is_constraint") is True
            or metadata.get("is_constraint") is True
            or declared_type in _HARD_CONSTRAINT_TYPES
            or (include_statement and bool(_HARD_CONSTRAINT_PREFIX.match(str(row.get("statement") or "")))))


_WHITESPACE = re.compile(r"\s+")



_TECHNICAL = re.compile(
    r"`[^`]+`|[^\s;]*[_/\\#][^\s;]*|[^\s;]+\.[^\s;.]+|\b[A-Z][A-Z0-9]{2,}\b"
)



_TECHNICAL_WINDOWS = re.compile(r"(?<![^\s;])[^\s;]*[_/\\#.][^\s;]*|\b[A-Z][A-Z0-9]{2,}\b")



def _normalize_identity(value: str) -> str:
    """Fold prose case while preserving case-sensitive code names and paths."""
    parts = []
    offset = 0
    matches = (_TECHNICAL.finditer(value) if "`" in value else (
        match for window in _TECHNICAL_WINDOWS.finditer(value)
        for match in _TECHNICAL.finditer(value, window.start(), window.end())
    ))
    for match in matches:
        parts.append(value[offset:match.start()].casefold())
        token = match.group()
        parts.append(token[1:-1] if token.startswith("`") else token)
        offset = match.end()
    parts.append(value[offset:].casefold())
    return _WHITESPACE.sub(" ", "".join(parts).strip())



def _normalize_statement(value: str) -> str:
    normalize_identity = _normalize_identity

    # Remove presentation wrappers, never characters inside identifiers,
    # paths or expressions. Case can be meaningful in all three.
    value = value or ""
    value = re.sub(r"(?<!\w)(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", value)
    value = normalize_identity(value)
    return value.rstrip(".!?。！？")


_NORMALIZATION_MAX_ENTRIES = 4096
_NORMALIZATION_MAX_BYTES = 16 * 1024 * 1024


@dataclass
class _NormalizationMemo:
    values: dict[str, str] = field(default_factory=dict)
    retained_bytes: int = 0


_NORMALIZATION_MEMO: ContextVar[_NormalizationMemo | None] = ContextVar(
    'flowmory_normalization_memo', default=None,
)


@contextmanager
def normalization_scope():
    """Reuse exact strings only during one synchronous compiler invocation."""
    memo = _NormalizationMemo()
    token = _NORMALIZATION_MEMO.set(memo)
    try:
        yield
    finally:
        memo.values.clear()
        memo.retained_bytes = 0
        _NORMALIZATION_MEMO.reset(token)


def normalize_statement(value: str) -> str:
    memo = _NORMALIZATION_MEMO.get()
    # Preserve falsey non-string and string-subclass behavior of the pure API.
    if memo is None or type(value) is not str:
        return _normalize_statement(value)
    if (cached := memo.values.get(value)) is not None:
        return cached
    normalized = _normalize_statement(value)
    remaining = _NORMALIZATION_MAX_BYTES - memo.retained_bytes
    if (len(memo.values) >= _NORMALIZATION_MAX_ENTRIES
            or len(value) + len(normalized) > remaining):
        return normalized
    try:
        payload_bytes = len(value.encode('utf-8')) + len(normalized.encode('utf-8'))
    except UnicodeEncodeError:
        # The original pure API also accepts lone surrogates. Do not introduce
        # an encoding requirement merely to account for optional scratch space.
        return normalized
    if payload_bytes <= remaining:
        memo.values[value] = normalized
        memo.retained_bytes += payload_bytes
    return normalized


def _claim_id(subject: str, statement: str, identity: str = "") -> str:
    material = f"{identity}\n{normalize_statement(subject)}\n{normalize_statement(statement)}"
    return "claim-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]



def _codex_v2_source(path: Path, tool: str) -> str | None:
    """Recognize only the dedicated Codex V2 snapshot namespaces."""
    if tool != "codex":
        return None
    for parent in path.parents:
        if parent.name == "current" and tuple(parent.parts[-4:]) == ("raw", "tool-snapshots", "codex", "current"):
            relative = path.relative_to(parent)
            if relative.parts[0] == "memories_v2-rollout_summaries" and len(relative.parts) > 1:
                return "rollout"
            if relative.as_posix() == "memories_v2-memory_summary.md":
                return "summary"
            break
    return None



def claim_is_proposal(claim: dict[str, Any]) -> bool:
    declared_type = str((claim.get("source_metadata") or {}).get("type") or "").strip().casefold()
    return declared_type in {"proposal", "suggestion"} or bool(re.match(
        r"^(?:\*\*)?(?:助手建议|assistant (?:proposal|suggestion))(?:\*\*)?\s*[:：]",
        claim.get("statement") or "", re.IGNORECASE,
    ))



def claim_delivery_role(claim: dict[str, Any]) -> str:
    """Respect explicit policies and native memory's declared section roles.

    A sentence-level "must" classifier cannot turn a past troubleshooting
    record into current policy. Unknown formats remain current conservatively.
    Derive this for old releases too; a saved role flag is not authority.
    """
    if claim.get("delivery_role") == "history":
        return "history"
    codex_v2 = None
    if claim.get("tool") == "codex":
        codex_v2 = {
            "codex-v2-rollout": "rollout", "codex-v2-summary": "summary",
        }.get(claim.get("source_format")) or _codex_v2_source(
            Path(str(claim.get("source_path") or "")), "codex",
        )
    if codex_v2 == "rollout" or claim_is_proposal(claim):
        return "history"
    metadata = claim.get('source_metadata') or {}
    declared_type = str(metadata.get('type') or '').strip().casefold()
    if _hard_constraint(claim, include_statement=False):
        return 'current'
    if declared_type in {'observation', 'report', 'task-record', 'history'}:
        return 'history'
    sections = [value.strip().casefold() for value in claim.get('section', [])
                if isinstance(value, str)]
    if codex_v2 == 'summary' and any(
            section in {"what's in memory", "older memory topics"} for section in sections):
        return 'history'
    if codex_v2 == 'summary' or str(claim.get('source_label') or '').casefold() in {'memory', 'memory_summary'}:
        task_group = any(value.startswith('task group:') for value in sections)
        if task_group and sections[-1:] in (['reusable knowledge'], ['failures and how to do differently']):
            return 'history'
        if 'recent tasks' in sections:
            return 'history'
    if (claim.get('source_type') == 'admitted-memory' or claim.get('kind') == 'workflow_record'):
        if claim.get('kind') == 'workflow_record' and _hard_constraint(claim):
            return 'current'
        return 'history'
    return 'current'



_EXPLICIT_GOAL_SECTIONS = frozenset({
    "目标", "验收", "goal", "goals", "acceptance criteria", "acceptance",
    "项目最终目标", "project goal", "project goals",
})



_COMPOUND_GOAL_SECTIONS = frozenset({
    "项目最终目标与写入归属",
    "project ultimate goal and ownership",
    "project goal and ownership",
})



_CONSTRAINT_SECTIONS = frozenset({
    "decisions", "requirements", "constraints", "policy", "决定", "要求", "约束", "规则",
    "硬约束与关键冲突", "硬性禁忌", "mandatory constraints", "写入归属", "ownership",
})



def is_approved_rule_source(claim: dict[str, Any]) -> bool:
    """Only the extractor's verified capture role grants rule authority.

    Frontmatter is confined to source_metadata; labels and filenames are display
    identity and cannot promote an old or unregistered snapshot.
    """
    return claim.get("source_role") == "rule"



def claim_section_roles(claim: dict[str, Any]) -> frozenset[str]:
    """Share section routing across fixed, structured and compatibility views."""
    if claim_evidence_kind(claim) == "observation":
        return frozenset()

    roles = set()
    for source in (claim, *(claim.get('provenance') or ())):
        if (not isinstance(source, dict) or source.get('evidence_kind') == 'observation'
                or claim_evidence_kind(source) == 'observation'):
            continue
        sections = {str(value).strip().casefold() for value in source.get("section", ())}
        if sections & _EXPLICIT_GOAL_SECTIONS:
            roles.add("goal")
        if sections & _CONSTRAINT_SECTIONS or _hard_constraint(source):
            roles.add("constraint")
        # Authority and section stay paired to one source. A display-priority
        # winner cannot erase a real goal or lend authority to another heading.
        if is_approved_rule_source(source) and sections & _COMPOUND_GOAL_SECTIONS:
            roles.update(("goal", "constraint"))
    return frozenset(roles)



def claim_evidence_kind(claim: dict[str, Any]) -> str:
    """Classify from source context. Prose cannot certify an execution."""

    if claim_is_proposal(claim):
        return "observation"
    if claim.get("verification_method") == "codex-git-head":
        return "verified_fact"
    # Only verified capture roles can supply current instruction authority.
    # Old filename/frontmatter-only records remain observations until recaptured.
    if claim.get("source_role") not in {"rule", "memory"}:
        return "observation"
    metadata = claim.get("source_metadata") or {}
    declared_type = str(metadata.get("type") or "").strip().casefold()
    if (claim.get("dated_observation") or declared_type in {"verification", "verified_fact", "test-result", "history"}
            or claim.get("delivery_role") == "history"
            or claim_delivery_role(claim) == "history"):
        return "observation"
    sections = {str(heading).strip().casefold() for heading in claim.get("section", [])}
    if sections & {"history", "archive", "changelog", "verification log", "observations",
                   "历史", "归档", "验证记录", "观察记录"}:
        return "observation"
    if declared_type == "decision" or _hard_constraint(claim, include_statement=False):
        return "desired"
    if declared_type in {"configuration", "config", "reference", "declared_reference"}:
        return "declared_reference"
    if sections & (_EXPLICIT_GOAL_SECTIONS | _CONSTRAINT_SECTIONS):
        return "desired"
    if _hard_constraint(claim):
        return "desired"
    if is_approved_rule_source(claim):
        return "desired"
    if sections & {"configuration", "settings", "配置", "设置"}:
        return "declared_reference"
    return "observation"



def _topic(statement: str) -> str | None:
    normalized = normalize_statement(statement)
    if ":" not in normalized:
        return None
    subject, value = normalized.split(":", 1)
    qualifier = re.search(r"\b(for|when|if)\s+(.+)$", value, re.I)
    return f"{subject}:{qualifier[1].lower()}:{qualifier[2]}" if qualifier else None



def _date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    compact = re.match(r"^(\d{4})(\d{2})(\d{2})(?:-|$)", value)
    if compact:
        value = "-".join(compact.groups())
    match = re.search(r"\d{4}-\d{2}-\d{2}(?:T\d{2}(?::|-)\d{2}(?::|-)\d{2}(?:Z|[+-]\d{2}:\d{2})?)?", value)
    if not match:
        return None
    try:
        date_text = match.group().replace("Z", "+00:00")
        if "T" in date_text:
            day, clock = date_text.split("T", 1)
            date_text = day + "T" + re.sub(r"^(\d{2})-(\d{2})-(\d{2})", r"\1:\2:\3", clock)
        parsed = datetime.fromisoformat(date_text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed > datetime.now(timezone.utc):
            return None
        return parsed.isoformat(timespec="seconds")
    except ValueError:
        return None



def _name(value: str) -> str:
    return re.sub(r"[^\w]+", " ", normalize_statement(value)).strip().casefold()



_EXPLICIT_APPLICABILITY = re.compile(
    r"(?:^|;)\s*(?:environment|worktree|host|tool|mode)\s*=", re.IGNORECASE,
)



_CODEX_REUSE_RULE = re.compile(
    r"(?:^|;)\s*reuse_rule\s*=\s*(.+?)(?=;\s*(?:cwd|environment|worktree|host|tool|mode)\s*=|$)",
    re.IGNORECASE,
)



def codex_reuse_condition(claim: dict[str, Any]) -> str:
    if claim.get("tool") != "codex" or not any(
            str(section).casefold().startswith("task group:") for section in claim.get("section") or ()):
        return ""
    applies = (claim.get("source_metadata") or {}).get("applies_to")
    match = _CODEX_REUSE_RULE.search(applies) if isinstance(applies, str) else None
    return match[1].strip() if match else ""



def statement_with_reuse_condition(claim: dict[str, Any]) -> str:
    statement = claim.get("statement", "")
    condition = codex_reuse_condition(claim)
    return f"{statement}（复用条件：{condition}）" if condition else statement



def _identity(claim: dict[str, Any]) -> str:
    scope = claim.get("scope")
    if claim.get("kind") == "workflow_record":
        return "workflow-record:" + str(claim.get("record_id") or "")
    if isinstance(scope, list):
        identity = "projects:" + ",".join(sorted(scope))
    elif scope == "unknown":
        identity = "unknown:" + str(claim.get("project_path") or claim.get("project_name") or "")
    else:
        identity = str(scope or "unknown")
    metadata = claim.get("source_metadata") or {}
    applies = metadata.get("applies_to")
    # Legacy cwd and free-form reuse guidance are source context. An explicit
    # selector separates variants without evaluating the current environment.
    if isinstance(applies, str) and _EXPLICIT_APPLICABILITY.search(applies):
        identity += "\ncondition:" + applies.strip()
    if reuse := codex_reuse_condition(claim):
        identity += "\nreuse_rule:" + reuse
    dimensions = [metadata.get(key, "") for key in ("environment", "resource", "attribute", "version")]
    if any(dimensions):
        identity += "\nsubject:" + json.dumps(dimensions, ensure_ascii=False)
    if worktree := metadata.get("worktree_path"):
        identity += "\nworktree:" + worktree
    for key in ("workflow_phases", "workflow_roles"):
        if claim.get(key):
            identity += "\n" + key + ":" + json.dumps(claim[key], ensure_ascii=False)
    return identity



def _proposition(statement: str) -> str:
    value = normalize_statement(statement)
    value = re.sub(r"\b(?:does|do|did)\s+(?:not|no longer)\s+|\b(?:not|never|no longer)\s+", "", value, flags=re.I)
    value = re.sub(r"不再|不得|禁止|不要|不", "", value)
    return " ".join(word[:-1] if word.endswith("s") and len(word) > 3 else word
                    for word in value.split())



def _claim_topic(claim: dict[str, Any]) -> str | None:
    metadata = claim.get("source_metadata") or {}
    if all(metadata.get(field) for field in ("environment", "resource", "attribute")):
        return "bound-attribute"
    explicit = metadata.get("topic")
    if explicit:
        return normalize_statement(explicit)
    if claim.get("table"):
        return "table:" + normalize_statement(next(iter(claim["table"].values())))
    cells = re.split(r";\s*", claim["normalized"])
    if len(cells) > 1 and all(re.match(r"[^:;]+:\s*\S", cell) for cell in cells):
        # Flattened key/value rows use the first cell as row identity, just as
        # Markdown tables do. Attribute values compete only within that row.
        return "row:" + cells[0] + ":" + ";".join(cell.split(":", 1)[0] for cell in cells[1:])
    topic = _topic(claim["statement"])
    if topic:
        return topic
    if claim.get("scope") != "unknown" and ":" in claim["normalized"]:
        label, value = claim["normalized"].split(":", 1)
        # Collection labels describe members, not competing scalar settings.
        if re.search(r"\b(?:supported\s+\w+|permissions|capabilities|requirements|features|sources|formats|options|notes)$",
                     label, re.I):
            return None
        flag = re.fullmatch(r"\s*(.+?)\s+(enabled|disabled|on|off|true|false|yes|no)\s*", value, re.I)
        return label + ":" + flag[1] if flag else label
    proposition = re.match(r"(.+?)\s+(uses?|requires?|supports?|stores?|is|are)\s+(.+)$", claim["normalized"], re.I)
    if proposition and claim.get("scope") != "unknown":
        if proposition[2].lower().rstrip("s") in {"require", "support", "store"}:
            # Several capabilities, requirements and stored objects can coexist.
            # Their positive/negative forms are compared by _proposition below.
            return "proposition:" + _proposition(claim["statement"])
        qualifier = re.search(r"\b(for|when|if)\s+(.+)$", proposition[3], re.I)
        return "proposition:" + proposition[1] + ":" + proposition[2].lower() + (
            ":" + qualifier[1].lower() + ":" + qualifier[2] if qualifier else "")
    return None



def _group_claims(claims: Iterable[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    by_match_key: dict[tuple[str, str, str], int] = {}
    for claim in claims:
        identity = _identity(claim) + "\n" + claim.get("evidence_kind", "")
        topic = _claim_topic(claim)
        keys = [("normalized", identity, claim["normalized"]),
                ("proposition", identity, _proposition(claim["statement"]))]
        if topic is not None:
            keys.append(("topic", identity, topic))
        group_index = min(
            (by_match_key[key] for key in keys if key in by_match_key),
            default=len(groups),
        )
        if group_index == len(groups):
            groups.append([])
        groups[group_index].append(claim)
        # Bridges join the earliest group without merging older groups. Their
        # keys must then resolve to that same group for later input claims.
        for key in keys:
            by_match_key[key] = min(by_match_key.get(key, group_index), group_index)
    return groups



def _choose_group(group: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    unique = {item["normalized"] for item in group}
    if len(unique) == 1:
        winner = max(group, key=lambda item: (claim_delivery_role(item) == 'current',
                     item.get("verified_at") or "", item["priority"], item.get("observed_at") or "", item["source_path"]))
        return winner, [item for item in group if item is not winner]
    # A timestamp written in native prose is not an independent verification.
    return None, group



def _claim_provenance(claim: dict[str, Any]) -> list[dict[str, Any]]:
    if claim.get('provenance'):
        return claim['provenance']
    metadata = claim.get('source_metadata') or {}
    return [{**{
        key: claim.get(key) for key in (
            "claim_id", "statement", "tool", "source_path", "source_sha256", "native_source_sha256", "revision_id",
            "source_label", "line", "end_line", "section", "captured_at", "document_at",
            "asserted_at", "verified_at", "evidence_kind", "source_role", "source_default_scope", "source_project_id",
            "kind", "is_constraint", "delivery_role", "dated_observation", "source_format",
        )
    }, 'source_metadata': {key: metadata[key] for key in ('type', 'is_constraint') if key in metadata}}]



def _align_evidence(rows: list[dict[str, Any]]) -> None:
    """Compare only exact, effective requirements with bound native results."""
    verified: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("evidence_kind") == "verified_fact" and row["status"] in {"active", "conflicted"}:
            verified.setdefault(_identity(row), []).append(row)
    for row in rows:
        if row.get("evidence_kind") != "desired" or row["status"] != "active":
            continue
        row["alignment_status"] = "unverified"
        metadata = row.get("source_metadata") or {}
        if not row.get("asserted_at") or not all(metadata.get(field) for field in (
            "environment", "resource", "attribute", "version",
        )):
            continue
        asserted_at = datetime.fromisoformat(row["asserted_at"])
        results = [fact for fact in verified.get(_identity(row), ())
                   if datetime.fromisoformat(fact["verified_at"]) >= asserted_at]
        # A disagreement from before the requirement took effect cannot
        # invalidate a later observation. Unresolved cycles still carry no proof.
        if (len({fact["normalized"] for fact in results}) != 1
                or any(fact.get("conflict_reason") for fact in results)):
            continue
        proofs = [source for fact in results for source in _claim_provenance(fact)
                  if source.get("verified_at") and datetime.fromisoformat(source["verified_at"]) >= asserted_at]
        if not proofs:
            continue
        row["alignment_status"] = "aligned" if results[0]["normalized"] == row["normalized"] else "unaligned"
        if row["alignment_status"] == "unaligned":
            row["counterevidence"] = [*(row.get("counterevidence") or ()), *proofs]



def _supersession_targets(value: str) -> list[str]:
    """Only explicit retirement language supplies a deterministic target."""
    targets: list[str] = []
    for sentence in re.split(r"(?<=[!?。；])\s*|(?<=\.)\s+|;", value):
        for pattern, suffix in (
            (r"(.+?)\s+(?:is|are|was|were|已)\s+(?:now\s+)?(?:historical(?:/superseded)?|superseded|obsolete|retired|withdrawn|replaced)\b",
             r"\s+(?:is|are|was|were|已)\s+(?:now\s+)?(?:historical(?:/superseded)?|superseded|obsolete|retired|withdrawn|replaced)\b"),
            (r"\bsupersedes\s+(.+?)(?:\s+for\s+|$)", None),
            (r"(.+?)(?:已被|已经被|已|已经)(?:取代|替代|废弃|淘汰|停用)",
             r"(?:已被|已经被|已|已经)(?:取代|替代|废弃|淘汰|停用)"),
            (r"不再(?:采用|使用|执行)(.+?)(?:，|,|。|$)", None),
        ):
            # These suffixes are necessary for a match; avoid quadratic failed
            # searches from the original unanchored .+? captures without them.
            if suffix is not None and re.search(suffix, sentence, re.I) is None:
                continue
            match = re.search(pattern, sentence, re.I)
            if match:
                target = match[1].strip()
                targets.extend(re.split(r",|\band\b|、", target, flags=re.I))
    return [target.strip(" `\"'.!?。") for target in targets if target.strip()]



_TARGET_STOP_WORDS = set("the a an old prior earlier historical current active new model plan note proposal language website public release direction for of is are by now this that daily".split())



def _target_matches(
    target: str, statement: str, *,
    text_cache: dict[str, tuple[str, bool, frozenset[str], frozenset[str]]] | None = None,
) -> bool:
    def stem(word: str) -> str:
        return word[:-3] if word.endswith("ing") and len(word) > 6 else word.rstrip("s")

    def prepared(value: str) -> tuple[str, bool, frozenset[str], frozenset[str]]:
        if text_cache is not None and value in text_cache:
            return text_cache[value]
        words = _name(value).split()
        result = (
            normalize_statement(value), bool(re.search(r"[\u4e00-\u9fff]", value)),
            frozenset(stem(word) for word in words if word not in _TARGET_STOP_WORDS),
            frozenset(stem(word) for word in words),
        )
        if text_cache is not None:
            text_cache[value] = result
        return result

    left, right = prepared(target), prepared(statement)
    if left[0] == right[0]:
        return True
    if left[1] and left[0] in right[0]:
        return True
    return bool(left[2]) and left[2] <= right[3]



def _explicit_retirements(claims: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    # The row identity is local to this compilation. Equal claims can share
    # a logical ID while a source-specific correction names just one row.
    retired: dict[int, dict[str, Any]] = {}
    by_identity: dict[str, list[dict[str, Any]]] = {}
    # Only pure derivations of this call's input are reused. Live evidence and
    # authorization remain outside these caches and are never retained here.
    parsed_targets: dict[str, list[str]] = {}
    corrective_text: dict[str, bool] = {}
    source_keys: dict[int, set[str]] = {}
    text_cache: dict[str, tuple[str, bool, frozenset[str], frozenset[str]]] = {}

    def targets_for(value: str) -> list[str]:
        if value not in parsed_targets:
            parsed_targets[value] = _supersession_targets(value)
        return parsed_targets[value]

    for claim in claims:
        by_identity.setdefault(_identity(claim), []).append(claim)
    for newer in claims:
        metadata = newer.get("source_metadata", {})
        targets = targets_for(newer["statement"] + "; " + metadata.get("scope", "") + "; " + metadata.get("applies_to", ""))
        source_targets = [value.strip(" []`\"'") for value in str(newer.get("supersedes") or "").split(",") if value.strip()]
        if not targets and not source_targets:
            continue
        identity = _identity(newer)
        unknown_owner = identity.startswith("unknown:")
        new_date = newer.get("verified_at") or newer.get("asserted_at") or newer.get("document_at")
        for older in by_identity[identity]:
            if older is newer:
                continue
            if older.get("evidence_kind") != newer.get("evidence_kind"):
                continue
            if unknown_owner:
                # Unknown ownership cannot retire a different source's facts.
                if older["source_path"] != newer["source_path"]:
                    continue
            old_date = older.get("verified_at") or older.get("asserted_at") or older.get("document_at")
            if old_date and new_date and old_date > new_date:
                continue
            if id(older) not in source_keys:
                source_keys[id(older)] = {older["claim_id"], older["source_path"], Path(older["source_path"]).name}
            source_match = any(target in source_keys[id(older)] for target in source_targets + targets)
            # Preserve the correction itself and safety/negation statements, even
            # when they mention a retired mechanism as a historical reference.
            old_text = older["statement"]
            if old_text not in corrective_text:
                corrective_text[old_text] = bool(targets_for(old_text)) or bool(re.search(
                    r"\b(?:do not|never|must not|not current|safeguard|safety|bind|defenses?|historical|supersedes?|override|overrides|removed|conflicts?)\b|不得|不要|不再|历史|安全", old_text, re.I,
                ))
            corrective = corrective_text[old_text]
            if source_match or (not corrective and any(
                _target_matches(target, old_text, text_cache=text_cache) for target in targets
            )):
                existing = retired.get(id(older))
                if existing is None or (newer.get("verified_at") or newer.get("asserted_at") or "") > (existing.get("verified_at") or existing.get("asserted_at") or ""):
                    retired[id(older)] = newer
    return retired



def _retirement_cycles(retired: dict[int, dict[str, Any]]) -> set[int]:
    cycles: set[int] = set()
    for row_id in retired:
        chain: list[int] = []
        while row_id in retired and row_id not in chain:
            chain.append(row_id)
            row_id = id(retired[row_id])
        if row_id in chain:
            cycles.update(chain[chain.index(row_id):])
    return cycles



def _current(claim: dict[str, Any], cutoff: datetime) -> bool:
    if claim.get("source_type") == "admitted-memory":
        # Durable reviewed memory does not expire merely because its original
        # event happened weeks ago. Each compilation revalidates live evidence.
        return True
    captured = _date(claim.get("captured_at") or claim.get("observed_at"))
    if not captured or datetime.fromisoformat(captured) < cutoff:
        return False
    if claim.get("dated_observation"):
        observed = _date(claim.get("observed_at"))
        return bool(observed and datetime.fromisoformat(observed) >= cutoff)
    # A current native reference may be stable for months. Capture freshness is
    # availability, not evidence that a factual assertion was verified today.
    return True



def _resolve_captured_claims(source_claims: list[dict[str, Any]], cutoff: datetime) -> list[dict[str, Any]]:
    """Resolve current source rows in capture order, retaining conflicting and retired evidence."""
    retirements = _explicit_retirements(source_claims)
    cycles = _retirement_cycles(retirements)
    retirements = {row_id: newer for row_id, newer in retirements.items()
                   if row_id not in cycles and id(newer) not in cycles}
    remaining = [claim for claim in source_claims if id(claim) not in retirements and id(claim) not in cycles]
    fresh = [claim for claim in remaining if _current(claim, cutoff)]
    stale = [{**claim, "status": "stale"} for claim in remaining if not _current(claim, cutoff)]
    groups = _group_claims(fresh)
    resolved: list[dict[str, Any]] = []
    superseded_provenance: dict[int, list[dict[str, Any]]] = {}
    for older in source_claims:
        if replacement := retirements.get(id(older)):
            superseded_provenance.setdefault(id(replacement), []).extend(_claim_provenance(older))
    for group in groups:
        by_value: dict[str, list[dict[str, Any]]] = {}
        for item in group:
            by_value.setdefault(item["normalized"], []).append(item)
        variants = []
        for same_value in by_value.values():
            winner, _ = _choose_group(same_value)
            assert winner is not None
            variants.append((winner, same_value))
        for winner, same_value in variants:
            provenance = [source for item in same_value for source in _claim_provenance(item)]
            published = {**winner, "status": "active", "provenance": provenance,
                         "evidence": sorted({source for item in same_value for source in item["evidence"]})}
            if any(item.get("required") for item in same_value):
                published["required"] = True
            if len(variants) > 1:
                published.update(status="conflicted", conflict_with=[
                    other["claim_id"] for other, _ in variants if other is not winner
                ])
            counterevidence = [source for item in same_value for source in item.get("counterevidence", ())]
            if counterevidence:
                published["counterevidence"] = counterevidence
            retired_sources = [source for item in same_value
                               for source in superseded_provenance.get(id(item), ())]
            if retired_sources:
                published["superseded_provenance"] = retired_sources
            inputs = [
                {"claim_id": item["claim_id"], "evidence_ids": item["evidence_ids"],
                 "counterevidence_ids": item["counterevidence_ids"]}
                for item in same_value if item.get("source_type") == "admitted-memory"
            ]
            if inputs:
                published["publication_inputs"] = inputs
            resolved.append(published)
            # Keep the individual source rows for the archive. Current
            # delivery uses their provenance on the grouped claim.
            resolved.extend({**item, "status": "co_support"} for item in same_value if item is not winner)

    resolved.extend({**claim, "status": "superseded", "superseded_by": retirements[id(claim)]["claim_id"],
                     "supersession_reason": "explicit_source_retirement"}
                    for claim in source_claims if id(claim) in retirements)
    cycle_claim_ids = {claim["claim_id"] for claim in source_claims if id(claim) in cycles}
    resolved.extend({**claim, "status": "conflicted", "conflict_reason": "cyclic_source_supersession",
                     "conflict_with": sorted(cycle_claim_ids - {claim["claim_id"]})}
                    for claim in source_claims if id(claim) in cycles)
    resolved.extend(stale)
    _align_evidence(resolved)
    return resolved



def _normalized_claim(claim: dict[str, Any]) -> str:
    statement = normalize_statement(claim["statement"])
    if claim.get("kind") != "workflow":
        return statement
    # Native and reviewed workflows carry their method outside the outcome
    # sentence. Rebuild the value from live fields, preserving literal case and
    # ordered steps instead of accepting a previously cached signature.
    signature = [
        statement,
        claim.get("workflow_trigger") or claim.get("trigger") or "",
        claim.get("workflow_steps") or claim.get("steps") or [],
        claim.get("workflow_exceptions") or claim.get("exceptions") or [],
        claim.get("workflow_verification") or claim.get("verification") or [],
    ]
    conditions = {key: claim[key] for key in (
        "workflow_phases", "workflow_roles", "workflow_preconditions", "preconditions",
        "workflow_skill_references", "skill_references",
    ) if claim.get(key)}
    if reuse := codex_reuse_condition(claim):
        conditions["reuse_rule"] = reuse
    if conditions:
        signature.append(conditions)
    return json.dumps(signature, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _resolve_claims(source_claims: list[dict[str, Any]], cutoff: datetime) -> list[dict[str, Any]]:
    """Resolve captured claims without trusting cached classifications or mutating inputs.

    The caller must authenticate ``verification_method='codex-git-head'`` and
    ``verified_at``; a timestamp or prose assertion alone never proves execution.
    Admitted memory's event authorization remains the caller's responsibility.
    """
    prepared = []
    for claim in source_claims:
        row = {"priority": 0, "source_path": "", "evidence": [],
               "source_metadata": {}, **claim}
        row["normalized"] = _normalized_claim(row)
        row["evidence_kind"] = claim_evidence_kind(row)
        prepared.append(row)
    return _resolve_captured_claims(prepared, cutoff)


resolve_claims = _resolve_claims


def applicability_fields(claim: dict[str, Any]) -> dict[str, str]:
    """Return exact selector values for rendering and equality comparisons."""
    metadata = claim.get('source_metadata') or {}
    fields = ('applies_to', 'environment', 'resource', 'attribute', 'version', 'worktree_path')
    values = {key: metadata[key] for key in fields if metadata.get(key)}
    if condition := codex_reuse_condition(claim):
        values['reuse_rule'] = condition
    return values


def render_applicability(claim: dict[str, Any]) -> str:
    """Keep a rule's selectors beside its text in every consumer projection."""
    return '; '.join(f'{key}={value}' for key, value in applicability_fields(claim).items())
