"""Native Markdown parsing adapted from LLM-WorkMem's 2026-11-16 working tree.

Copyright (c) 2026 Xuan Guo. MIT; see LICENSE.
Only deterministic text extraction is shared; source authorization stays in Flowmory.
"""
from __future__ import annotations

import hashlib
import json
import re
import warnings
from itertools import groupby
from typing import Any, Iterator

from flowmory.native_workflow_blocks import parse_codex_step_skill
from flowmory.federation_resolve import (
    _date, _identity, _claim_id, normalize_statement, claim_delivery_role, claim_evidence_kind,
)

def _codex_v2_rollout_preamble(text: str) -> tuple[str, dict[str, str]]:
    """Keep generated identity metadata out of claims without moving source lines."""
    lines = text.splitlines(keepends=True)
    metadata = {}
    for index, raw in enumerate(lines):
        match = re.match(r"^(thread_id|updated_at|rollout_path|cwd|git_branch):\s*(.*)$", raw.strip().lstrip("\ufeff"))
        if not match:
            break
        metadata[match[1]] = match[2].strip()
        lines[index] = "\n" if raw.endswith("\n") else ""
    return "".join(lines), metadata

_METADATA = re.compile(
    r"^(scope|applies_to|project_id|project_ids|project_path|project|date|updated|updated_at|"
    r"asserted|asserted_at|verified|verified_at|supersedes|topic|title|description|"
    r"status|type|tags|source|sources|environment|resource|attribute|version):\s*(.*)$", re.I,
)

_SKIP_SECTIONS = {"rollout_summary_files", "rollout summary files", "keywords", "see also"}

_COMMENT_OR_INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|<!--")

def _strip_line_comments(raw: str, line_no: int, comment_line: int | None) -> tuple[str, int | None]:
    """Keep inline code and replace each comment with a word boundary."""
    parts: list[str] = []
    start = 0
    while True:
        if comment_line is not None:
            end = raw.find("-->", start)
            if end < 0:
                return "".join(parts), comment_line
            start = end + 3
            comment_line = None
        match = _COMMENT_OR_INLINE_CODE.search(raw, start)
        if match is None:
            parts.append(raw[start:])
            return "".join(parts), None
        if match[1]:
            parts.append(raw[start:match.end()])
        else:
            parts.extend((raw[start:match.start()], " "))
            comment_line = line_no
        start = match.end()

def _markdown_blocks(text: str, *, section_headings: list[str] | None = None,
                     section_contexts: list[list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    """Keep section metadata attached until all sibling evidence has been read."""
    document: dict[str, Any] = {"heading": "", "metadata": {}, "events": [], "tasks": {}}
    stack = [document]
    blocks: list[dict[str, Any]] = []
    pending: dict[str, Any] | None = None
    fence: str | None = None
    fence_indent = 0
    comment_line: int | None = None
    frontmatter = False
    table_header: list[str] | None = None

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            blocks.append(pending)
            pending = None

    for line_no, raw in enumerate(text.splitlines(), 1):
        if fence is not None:
            closing = re.fullmatch(r"( *)(`{3,}|~{3,})[ \t]*", raw)
            if (closing and len(closing[1]) <= max(3, fence_indent)
                    and closing[2].startswith(fence)):
                fence = None
            continue
        if comment_line is not None or ("<!--" in raw and not re.match(r"^\s*(?:`{3,}|~{3,})", raw)):
            raw, comment_line = _strip_line_comments(raw, line_no, comment_line)
        line = raw.strip()
        if line_no == 1 and line == "---":
            frontmatter = True
            continue
        if frontmatter:
            if line == "---":
                frontmatter = False
            elif match := _METADATA.match(line):
                document["metadata"][match[1].lower()] = match[2].strip("\"'")
            continue
        if marker := re.match(r"^(?:`{3,}|~{3,})", line):
            flush()
            fence = marker[0]
            fence_indent = len(raw) - len(raw.lstrip(" "))
            continue
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", line)
        if heading:
            flush()
            if section_headings is not None:
                section_headings.append(heading[2])
            level = len(heading[1])
            while len(stack) > 1 and stack[-1]["level"] >= level:
                stack.pop()
            section: dict[str, Any] = {"heading": heading[2], "level": level, "line": line_no,
                                       "metadata": {}, "events": [], "tasks": {}}
            if task := re.match(r"Task\s+(\d+):", heading[2], re.I):
                stack[-1]["tasks"][task[1]] = section
            stack.append(section)
            if section_contexts is not None:
                section_contexts.append(list(stack))
            table_header = None
            continue
        if any(section["heading"].lower() in _SKIP_SECTIONS for section in stack):
            flush()
            if stack[-1]["heading"].lower() in {"rollout_summary_files", "rollout summary files"}:
                event = re.search(r"(?:rollout_summaries|extensions/ad_hoc/notes)/([^\s)]+)", line)
                if event:
                    owner = stack[-2]
                    updated = re.search(r"updated_at=([^\s,)]+)", line)
                    owner["events"].append({
                        "source": event[0], "session_started_at": _date(event[1]),
                        "updated_at": _date(updated[1]) if updated else None,
                    })
            continue
        if match := _METADATA.match(line):
            flush()
            stack[-1]["metadata"][match[1].lower()] = match[2].strip("\"'")
            continue
        if not line or re.fullmatch(r"[-*_]{3,}", line) or line.startswith(("<!--", "↳")):
            flush()
            table_header = None
            continue
        if line.startswith("|") and line.endswith("|"):
            flush()
            cells = [cell.replace(r"\|", "|").strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
            if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
                continue
            if table_header is None:
                table_header = cells
                continue
            table = dict(zip(table_header, cells))
            blocks.append({"text": "; ".join(f"{key}: {value}" for key, value in table.items()),
                           "line": line_no, "end_line": line_no, "format": "table", "table": table,
                           "sections": list(stack)})
            continue
        table_header = None
        marker = re.match(r"^(?:[-*+]\s+|\d+[.)]\s+|>\s*)(.*)$", line)
        if marker:
            flush()
            kind = "list" if not line.startswith(">") else "quote"
            pending = {"text": marker[1], "line": line_no, "end_line": line_no,
                       "format": kind, "sections": list(stack),
                       "ordered": bool(re.match(r"^\d+[.)]\s+", line))}
        elif pending is not None and (pending["format"] == "paragraph" or raw[:1].isspace()):
            pending["text"] += " " + line
            pending["end_line"] = line_no
        else:
            flush()
            pending = {"text": line, "line": line_no, "end_line": line_no,
                       "format": "paragraph", "sections": list(stack)}
    flush()
    if comment_line is not None:
        warnings.warn(f"unclosed_html_comment at line {comment_line}", stacklevel=2)
    return blocks

def _project_memory_blocks(blocks: list[dict[str, Any]], filename: str) -> Iterator[dict[str, Any]]:
    """Read explicit dated project decisions and document observations as whole records."""
    decision = filename == "DECISIONS.md"
    kind = "decision" if decision else "observation"
    substantive = {"决策内容"} if decision else {"验证项", "验证手段"}

    def heading(block: dict[str, Any]) -> tuple[int, str]:
        return next(((section["line"], section["heading"]) for section in reversed(block["sections"])
                     if section.get("level") == 3), (0, ""))

    def field_name(block: dict[str, Any]) -> str:
        match = re.match(r"^([^:：]+)[:：]\s*\S", block["text"].replace("**", "", 2))
        return match[1].strip() if match else ""

    for (line, title), group in groupby(blocks, key=heading):
        dated = re.fullmatch(r"\[(\d{4}-\d{2}-\d{2})\]\s+(\S.*)", title)
        document_at = _date(dated[1]) if dated else None
        if not document_at:
            yield from (block for block in group
                        if decision or field_name(block) not in {"结果", "状态"})
            continue
        members = list(group)
        if not any(field_name(block) in substantive for block in members):
            continue
        yield {**members[0], "text": " ".join([dated[2], *(block["text"] for block in members)]),
               "line": line, "end_line": members[-1]["end_line"], "format": "section",
               "record_kind": kind, "document_at": document_at}

def _combine_native_workflows(entries):
    """Join explicit workflow sections from one file without inferring steps."""
    groups: dict[int, tuple[str, list]] = {}
    aliases = {"trigger": "trigger", "适用条件": "trigger", "steps": "steps", "步骤": "steps",
               "触发条件": "trigger", "phase": "phases", "阶段": "phases", "工作阶段": "phases",
               "role": "roles", "roles": "roles", "执行角色": "roles", "角色": "roles",
               "preconditions": "preconditions", "前置条件": "preconditions",
               "exceptions": "exceptions", "例外": "exceptions",
               "verification": "verification", "验收": "verification", "验收标准": "verification",
               "验收证据": "verification"}
    for block, claim in entries:
        sections = block["sections"]
        for index, section in enumerate(sections[:-1]):
            title = re.fullmatch(r"(?:workflow|工作流)[:：]\s*(.+)", section["heading"], re.I)
            if not title:
                continue
            field = aliases.get(sections[index + 1]["heading"].casefold())
            if field:
                groups.setdefault(id(section), (title[1], []))[1].append((field, block, claim))
            break
    replacements, removed = {}, set()
    for title, members in groups.values():
        fields: dict[str, list[str]] = {}
        skill_references = []
        ordered = True
        for field, block, claim in members:
            values = fields.setdefault(field, [])
            statement = claim["statement"]
            if field == "steps":
                ordered = ordered and bool(block.get("ordered"))
                if block.get("ordered") and claim.get("tool") == "codex":
                    statement, reference = parse_codex_step_skill(
                        statement, len(values) + 1, allow_unwrapped=block["line"] == block["end_line"],
                    )
                    if reference:
                        skill_references.append(reference)
            values.append(statement)
        first = members[0][2]
        if (not ordered or not {"trigger", "verification"} <= fields.keys()
                or any(_identity(claim) != _identity(first)
                       or claim_delivery_role(claim) != claim_delivery_role(first)
                       or claim.get("decision_state") for _, _, claim in members)):
            continue
        signature = {**fields, "skill_references": skill_references} if skill_references else fields
        normalized = json.dumps(signature, ensure_ascii=False, sort_keys=True)
        # Workflow steps can contain case-sensitive literals and arguments.
        content_digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        combined = {
            **first, "kind": "workflow", "statement": title, "subject": title,
            "normalized": normalized,
            "end_line": members[-1][2]["end_line"],
            "workflow_trigger": "；".join(fields["trigger"]), "workflow_steps": fields.get("steps", []),
            **{"workflow_" + k: fields[k] for k in ("roles", "phases", "preconditions") if k in fields},
            "workflow_exceptions": fields.get("exceptions", []), "workflow_verification": fields["verification"],
            **({"workflow_skill_references": skill_references} if skill_references else {}),
            "source_metadata": {**first["source_metadata"], "topic": "native-workflow:" + normalize_statement(title)},
        }
        combined["delivery_role"] = claim_delivery_role(combined)
        combined["evidence_kind"] = claim_evidence_kind(combined)
        identity_suffix = "\n" + combined["evidence_kind"] if combined["evidence_kind"] != "observation" else ""
        combined["claim_id"] = _claim_id(title, content_digest, _identity(combined) + identity_suffix)
        replacements[id(first)] = combined
        removed.update(id(claim) for _, _, claim in members[1:])
    return [replacements.get(id(claim), claim) for _, claim in entries if id(claim) not in removed]


def decision_fields(headings, metadata):
    """Use explicit headings only. Never infer authority from statement text."""
    labels = {str(h).strip().casefold() for h in headings}
    labels.add(str(metadata.get('status', '')).strip().casefold())
    if labels & {'已撤回的决定', '已撤回', 'withdrawn', 'withdrawn decisions', 'superseded'}:
        state = 'withdrawn'
    elif labels & {'未决事项', '未决', '待确认', 'open questions', 'unresolved',
                   'unresolved decisions', 'pending', 'pending decisions'}:
        state = 'unresolved'
    elif labels & {'现行决定', 'active decisions'}:
        state = 'active'
    else:
        return {}
    key = re.fullmatch(r'\[\d{4}-\d\d-\d\d\]\s+(.+?)(?:（未决）|（已撤回）)?', headings[-1]) if headings else None
    return {'decision_state': state, **({'decision_key': key[1]} if key else {})}
