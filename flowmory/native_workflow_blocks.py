"""Adapt explicit native Markdown formats without reading other files."""

# Adapted from LLM-WorkMem's 2026-11-16 working tree.
# Copyright (c) 2026 Xuan Guo. MIT; see LICENSE.
from __future__ import annotations

import re
from pathlib import Path


_PATTERN_COLUMNS = ("场景", "立即执行", "使用 Skill")
_SKILL_NAME = re.compile(r"/?([a-zA-Z0-9]+(?:[-_.][a-zA-Z0-9]+)*)")
_EMPTY_NAMES = {"none", "null", "n/a", "na"}
_FAILURE_SECTION = "failures and how to do differently"
_FAILURE_ORDER = ("symptom", "cause", "fix")
_FAILURE_TOKEN = re.compile(
    r"(?P<ticks>`+)|(?<!\S)(?:\*\*(?P<bold>symptom|cause|fix)(?::\*\*|\*\*:)"
    r"|(?P<plain>symptom|cause|fix):)[ \t]*",
    re.IGNORECASE,
)
_ARROW_TOKEN = re.compile(r"(?P<ticks>`+)|(?<!\S)->(?!\S)")
_STEPS_TITLE = re.compile(r"^(?:(?:[^:]+ )?(?:routine|workflow|procedure|runbook|steps|sequence)"
                          r"|工作流|流程|步骤链?)\s*[:：]\s*", re.IGNORECASE)
_NAVIGATION_TOKEN = re.compile(r"[a-zA-Z0-9_.~:/\\#-]+|\[[^\]]+\]\([^)]*\)")
_SKILL_ANNOTATION = re.compile(
    r"(?:^|(?<!\s)\s+)(?P<opening>[(\[])?(?P<relation>Related|Required) skill:\s*"
    r"(?P<value>`[^`]+`|[^\s`)\]]+)(?P<closing>[)\]])?$",
    re.IGNORECASE,
)
_CODEX_SKILL_PATH = re.compile(r"(?:[^\n]*/)?\.codex/skills/([^/]+)/SKILL\.md")


def _has_content(text: str) -> bool:
    return text.casefold() not in _EMPTY_NAMES and any(character.isalnum() for character in text)


def parse_codex_step_skill(
    text: str, step_index: int, *, allow_unwrapped: bool = True,
) -> tuple[str, dict | None]:
    """Bind an explicit Codex Skill annotation to the step that carries it."""
    annotation = _SKILL_ANNOTATION.search(text)
    if (not annotation or (not allow_unwrapped and not annotation["opening"])
            or {None: None, "(": ")", "[": "]"}[annotation["opening"]] != annotation["closing"]):
        return text, None
    name = annotation["value"].strip("`")
    if path := _CODEX_SKILL_PATH.fullmatch(name):
        name = path[1]
    match = _SKILL_NAME.fullmatch(name)
    if not match or not _has_content(match[1]):
        return text, None
    reference = {"step_index": step_index, "name": match[1], "host": "codex"}
    if annotation["relation"].casefold() == "required":
        reference["required"] = True
    return text[:annotation.start()].strip(), reference


def _opencode_pattern(block: dict) -> dict:
    table = block.get("table")
    if block["format"] != "table" or not table or any(column not in table for column in _PATTERN_COLUMNS):
        return block
    trigger, action, skill = (table[column].strip() for column in _PATTERN_COLUMNS)
    if not _has_content(trigger) or not _has_content(action):
        return block
    if skill.startswith("`") and skill.endswith("`"):
        skill = skill[1:-1]
    references = []
    if (match := _SKILL_NAME.fullmatch(skill)) and _has_content(match[1]):
        references.append({"step_index": 1, "name": match[1], "host": "opencode"})
    return {**block, "native_workflow": {
        "workflow_trigger": trigger, "workflow_steps": [action],
        "workflow_skill_references": references,
    }}


def _outside_code_tokens(text: str, pattern: re.Pattern[str]):
    tokens = list(pattern.finditer(text))
    # Equal-length backtick runs close inline code. Pair their positions
    # without scanning each possible opening run against the rest of the block.
    next_run = {}
    closures = {}
    for index in range(len(tokens) - 1, -1, -1):
        if ticks := tokens[index]["ticks"]:
            length = len(ticks)
            if length in next_run:
                closures[index] = next_run[length]
            next_run[length] = index
    index = 0
    while index < len(tokens):
        if index in closures:
            index = closures[index] + 1
            continue
        if not tokens[index]["ticks"]:
            yield tokens[index]
        index += 1


def _failure_fields(text: str) -> list[tuple[str, str]]:
    labels = list(_outside_code_tokens(text, _FAILURE_TOKEN))
    if not labels or labels[0].start() != 0:
        return []
    fields = []
    for index, label in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(text)
        value = text[label.end():end].strip()
        if not _has_content(value):
            return []
        fields.append(((label["bold"] or label["plain"]).lower(), value))
    return fields


def _codex_task_step(block: dict) -> dict:
    if block["format"] != "list":
        return block
    headings = [section["heading"].strip().casefold() for section in block["sections"]]
    if (headings[-1] not in {"user preferences", "reusable knowledge"}
            or not any(heading.startswith("task group:") for heading in headings[:-1])):
        return block
    text = block["text"]
    parts = []
    start = 0
    for arrow in _outside_code_tokens(text, _ARROW_TOKEN):
        parts.append(text[start:arrow.start()].strip())
        start = arrow.end()
    parts.append(text[start:].strip())
    if not all(_has_content(part) for part in parts):
        return block
    if headings[-1] == "user preferences":
        if (len(parts) == 2 and (trigger := re.fullmatch(r"when\s+(\S.*)", parts[0], re.IGNORECASE))
                and _has_content(trigger[1])):
            return {**block, "native_conditional_rule": True, "native_workflow": {
                "workflow_trigger": trigger[1], "workflow_steps": [parts[1]],
            }}
        return block
    if len(parts) < 3:
        return block
    title = _STEPS_TITLE.match(parts[0])
    if title:
        parts[0] = parts[0][title.end():]
    references = []
    for index, step in enumerate(parts):
        parts[index], reference = parse_codex_step_skill(step, index + 1)
        # A detached note after a multi-line chain cannot name a specific step.
        if reference and (index < len(parts) - 1 or block["line"] == block["end_line"]
                          or _SKILL_ANNOTATION.search(step)["opening"]):
            references.append(reference)
    navigation = all(_NAVIGATION_TOKEN.fullmatch(step.strip("`")) for step in parts)
    path_only = navigation and (not title or all(re.search(r"[./\\#]", step) for step in parts))
    if path_only or not all(_has_content(step) for step in parts):
        return block
    return {**block, "native_workflow": {
        "workflow_steps": parts, "workflow_skill_references": references,
    }}


def _codex_failure(blocks: list[dict], start: int) -> tuple[dict, int] | None:
    first = blocks[start]
    sections = first["sections"]
    if not any(section["heading"].strip().casefold() == _FAILURE_SECTION for section in sections):
        return None
    fields = []
    for end in range(start, min(start + len(_FAILURE_ORDER), len(blocks))):
        block = blocks[end]
        if block["format"] not in {"list", "paragraph"}:
            return None
        if end > start and (block["sections"][-1] is not sections[-1]
                            or block["line"] != blocks[end - 1]["end_line"] + 1):
            return None
        new_fields = _failure_fields(block["text"])
        if not new_fields:
            return None
        fields.extend(new_fields)
        if tuple(label for label, _ in fields) != _FAILURE_ORDER[:len(fields)]:
            return None
        if len(fields) == len(_FAILURE_ORDER):
            failure = dict(fields)
            return {
                **first,
                "text": " ".join(item["text"] for item in blocks[start:end + 1]),
                "end_line": block["end_line"],
                "native_workflow": {
                    "workflow_trigger": failure["symptom"],
                    "workflow_steps": [failure["fix"]],
                    "workflow_failure": failure,
                },
            }, end + 1
    return None


def adapt_native_workflow_blocks(tool: str, path: Path, blocks: list[dict]) -> list[dict]:
    """Preserve raw block references and attach only explicitly named fields."""
    if tool == "opencode" and path.name == "patterns.md":
        return [_opencode_pattern(block) for block in blocks]
    if tool != "codex":
        return blocks
    result = []
    index = 0
    while index < len(blocks):
        if adapted := _codex_failure(blocks, index):
            block, index = adapted
        else:
            block = _codex_task_step(blocks[index])
            index += 1
        result.append(block)
    return result
