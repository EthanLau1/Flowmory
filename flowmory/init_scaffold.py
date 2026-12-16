"""Create a new wiki directory tree (Flowmory INIT)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from flowmory.profiles import (
    DEFAULT_PROFILE,
    DEFAULT_SOURCE_TYPES as DEFAULT_SOURCE_TYPES,
    get_profile_spec,
    render_agents_md,
    render_index_md,
    render_purpose_md,
    render_overview_md,
)

# Thin CLAUDE.md for Claude Code: imports AGENTS.md (see https://code.claude.com/docs/en/memory#agents-md).
CLAUDE_MD_STUB = """@AGENTS.md

## Flowmory (Claude Code)

Domain schema and conventions live in **AGENTS.md** (co-edited with the wiki). This file is fixed: edit `AGENTS.md` to change rules; keep the `@AGENTS.md` import so Claude Code loads the same content as other agents.
"""


def wiki_markers_exist(wiki_root: Path) -> bool:
    return (wiki_root / "wiki" / "index.md").is_file() and (wiki_root / "wiki" / "log.md").is_file()


def render_log_md(today: str, domain: str) -> str:
    return f"""# Wiki Log

Append-only. Format: `## [YYYY-MM-DD] <operation> | <title>`
Quick view: `grep "^## \\[" log.md | tail -10`

---

## [{today}] init | {domain}
"""


def render_eval_suite_template() -> str:
    return """# question | expected_slug
# Replace with your real workflow-memory and project questions.
workflow memory governance model | memory-governance
tool harvest automation workflow | tool-harvest
"""


def _wiki_page(today: str, title: str, kind: str, tags: str, body: str, links: tuple[str, ...]) -> str:
    related = "\n".join(f"- [[{link}]]" for link in links)
    return f"""---
title: {title}
type: {kind}
tags: [{kind}, {tags}]
sources: []
updated: {today}
---

# {title}

{body}

## See Also

{related}
"""


def render_memory_policy_md(today: str) -> str:
    return _wiki_page(
        today, "Memory Policy", "concept", "memory, policy",
        """The global layer holds durable working style, communication preferences, and cross-project rules.

## Key Points

- Keep project-specific analysis out of the global layer.
- Promote only stable, reusable patterns.
- Treat the wiki as the source of truth for long-lived memory.""",
        ('workflow-policy', 'architecture-policy', 'what-survives-promotion'),
    )


def render_workflow_policy_md(today: str) -> str:
    return _wiki_page(
        today, "Workflow Policy", "concept", "workflow, epev",
        """The default workflow is explore, plan, execute, verify.

## Key Points

- Do not write first when the task still needs clarification.
- Make review and verification explicit steps.
- Keep high-impact changes small and test after each edit.""",
        ('memory-policy', 'architecture-policy', 'tooling-policy'),
    )


def render_architecture_policy_md(today: str) -> str:
    return _wiki_page(
        today, "Architecture Policy", "concept", "architecture, hub",
        """The wiki is the shared knowledge body; tools are readers and writers, not the final memory store.

## Key Points

- Use the wiki as the durable coordination layer.
- Keep raw inputs separate from curated pages.
- Prefer links and snapshots over implicit state.""",
        ('project-memory', 'claude-code', 'obsidian'),
    )


def render_tooling_policy_md(today: str) -> str:
    return _wiki_page(
        today, "Tooling Policy", "concept", "tooling, claude-code, cursor, vscode, opencode",
        """Claude Code, Codex, VSCode, Trae, Cursor, and OpenCode are execution surfaces that read the same wiki rules.

## Key Points

- Keep the rules centralized.
- Let tools read the same source of truth.
- Reuse the same memory shape across tools.""",
        ('architecture-policy', 'memory-policy', 'claude-code'),
    )


def render_project_memory_md(today: str) -> str:
    return _wiki_page(
        today, "Project Memory", "entity", "memory, project",
        """Project memory is the local place for bugs, implementation notes, and project-specific judgment.

## Key Points

- Keep project facts local.
- Promote only durable working rules.
- Do not let project noise overwrite the global layer.""",
        ('memory-policy', 'architecture-policy'),
    )


def render_legacy_source_vault_md(today: str) -> str:
    return _wiki_page(
        today, "Legacy Source Vault", "entity", "legacy, source, vault",
        """This node represents older source material that has been migrated into the wiki.

## Key Points

- Historical material remains readable.
- Current rules live in flowmory.
- The vault is a source, not the active memory center.""",
        ('memory-policy', 'project-memory', 'obsidian'),
    )


def render_obsidian_md(today: str) -> str:
    return _wiki_page(
        today, "Obsidian", "entity", "vault, notes",
        "Obsidian is the historical note surface, now treated as a legacy source vault in this setup.",
        ('legacy-source-vault', 'project-memory'),
    )


def render_claude_code_md(today: str) -> str:
    return _wiki_page(
        today, "Claude Code", "entity", "tool, claude-code, cli",
        "Claude Code is one of the tool surfaces that reads the shared wiki rules and memory.",
        ('tooling-policy', 'memory-governance'),
    )


def render_tool_harvest_md(today: str) -> str:
    return _wiki_page(
        today, "Tool Harvest", "entity", "harvest, automation",
        """Canonical hub for recurring tool-memory harvest snapshots.

## Notes

- Use this as the stable wikilink target for `[[tool-harvest]]`.""",
        ('memory-governance', 'overview'),
    )


def render_promotion_insight_md(today: str) -> str:
    return _wiki_page(
        today, "What Survives Promotion", "insight", "promotion, memory",
        "Only stable working style, communication preferences, and AI rules should move into the global layer.",
        ('memory-policy', 'project-memory', 'obsidian'),
    )


def init_wiki_tree(
    wiki_root: Path,
    *,
    domain: str,
    source_types: str,
    force: bool,
    profile: str = DEFAULT_PROFILE,
) -> None:
    """
    Create wiki layout under wiki_root. Aligns with skills/flowmory INIT references.
    Raises FileExistsError if wiki exists and force is False.
    """
    wiki_root = wiki_root.resolve()
    if wiki_markers_exist(wiki_root) and not force:
        raise FileExistsError(
            f"Wiki already exists at {wiki_root} (found wiki/index.md and wiki/log.md). "
            "Use --force to overwrite."
        )

    today = date.today().isoformat()
    spec = get_profile_spec(profile)

    (wiki_root / "assets").mkdir(parents=True, exist_ok=True)
    (wiki_root / "raw").mkdir(parents=True, exist_ok=True)
    for _section_name, sub in spec.tree_sections:
        (wiki_root / "wiki" / sub).mkdir(parents=True, exist_ok=True)

    (wiki_root / "AGENTS.md").write_text(
        render_agents_md(domain, source_types, profile), encoding="utf-8"
    )
    (wiki_root / "CLAUDE.md").write_text(CLAUDE_MD_STUB, encoding="utf-8")
    (wiki_root / "wiki" / "index.md").write_text(
        render_index_md(domain, profile), encoding="utf-8"
    )
    (wiki_root / "wiki" / "log.md").write_text(render_log_md(today, domain), encoding="utf-8")
    (wiki_root / "wiki" / "purpose.md").write_text(
        render_purpose_md(domain, today, profile), encoding="utf-8"
    )
    (wiki_root / "wiki" / "overview.md").write_text(
        render_overview_md(domain, today, profile), encoding="utf-8"
    )
    (wiki_root / "wiki" / "concepts" / "memory-policy.md").write_text(
        render_memory_policy_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "concepts" / "workflow-policy.md").write_text(
        render_workflow_policy_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "concepts" / "architecture-policy.md").write_text(
        render_architecture_policy_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "concepts" / "tooling-policy.md").write_text(
        render_tooling_policy_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "entities" / "project-memory.md").write_text(
        render_project_memory_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "entities" / "legacy-source-vault.md").write_text(
        render_legacy_source_vault_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "entities" / "obsidian.md").write_text(
        render_obsidian_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "entities" / "claude-code.md").write_text(
        render_claude_code_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "entities" / "tool-harvest.md").write_text(
        render_tool_harvest_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "insights" / "what-survives-promotion.md").write_text(
        render_promotion_insight_md(today), encoding="utf-8"
    )
    (wiki_root / "wiki" / "eval-suite.txt").write_text(
        render_eval_suite_template(),
        encoding="utf-8",
    )

    _ensure_cbmem_sources_json(wiki_root)


def _ensure_cbmem_sources_json(wiki_root: Path) -> str:
    """Write (or merge) the ``cbmem`` section of ``flowmory-sources.json`` and
    print a one-line install status. Returns the printed line so the caller
    can echo it elsewhere if desired.
    """
    import json
    import os
    from pathlib import Path as _P

    bin_path = _P(os.environ.get("HOME", str(_P.home()))) / "bin" / "codebase-memory-mcp"
    installed = bin_path.is_file()
    status_line = (
        "CBMEM: installed (run `flowmory cbmem doctor` to verify)"
        if installed
        else "CBMEM: not installed (run `bash automation/install-cbmem.sh`)"
    )

    sources_path = wiki_root / "flowmory-sources.json"
    if sources_path.is_file():
        try:
            payload = json.loads(sources_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
    else:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    cbmem_block = payload.get("cbmem")
    if not isinstance(cbmem_block, dict):
        cbmem_block = {}
    cbmem_block.setdefault("projects", [])
    cbmem_block.setdefault("search_queries", ["<TODO>", "<FIXME>", "<XXX>"])
    payload["cbmem"] = cbmem_block
    sources_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    print(status_line)
    return status_line
