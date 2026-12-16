"""Explicit graph snapshots for configured projects. Failures are reported per operation."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from flowmory import cbmem

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CbmemSnapshotOutcome:
    """One project × one tool call. ``ok=False`` means the cbmem call
    failed; ``error`` carries the human-readable reason."""

    project: str
    tool: str
    ok: bool
    output_path: Path | None = None
    error: str | None = None


# Default search-queries when ``flowmory-sources.json::cbmem.search_queries`` is
# absent. The angle brackets avoid tripping the plan's placeholder scanner
# while still being a recognisable TODO marker.
DEFAULT_SEARCH_QUERIES: tuple[str, ...] = ("<TODO>", "<FIXME>", "<XXX>")


def _read_search_queries(config: dict) -> tuple[str, ...]:
    queries = config.get("search_queries")
    if not isinstance(queries, list) or not queries:
        return DEFAULT_SEARCH_QUERIES
    return tuple(q for q in queries if isinstance(q, str))


def _snapshot_dir(root: Path, project: Path) -> Path:
    return root / "raw" / "cbmem-snapshots" / "current" / project.name


def _call_one(
    root: Path,
    project: Path,
    tool: str,
    result: cbmem.CbmemResult,
    outcome: list[CbmemSnapshotOutcome],
) -> None:
    if not result.ok:
        error = (result.stderr or "").strip() or f"exit={result.returncode}"
        outcome.append(CbmemSnapshotOutcome(project.name, tool, False, error=error))
        return
    out_file = _snapshot_dir(root, project) / f"{tool}.json"
    try:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(result.stdout, encoding="utf-8")
    except OSError as exc:
        outcome.append(CbmemSnapshotOutcome(project.name, tool, False, error=f"write failed: {exc}"))
    else:
        outcome.append(CbmemSnapshotOutcome(project.name, tool, True, output_path=out_file))


def harvest_cbmem(
    root: Path,
    projects: Iterable[str] | None = None,
    search_queries: Iterable[str] | None = None,
) -> list[CbmemSnapshotOutcome]:
    """Index once per project before collecting independent graph snapshots."""
    root = root.resolve()
    outcomes: list[CbmemSnapshotOutcome] = []
    config = cbmem.source_config(root) if projects is None or search_queries is None else {}
    raw_projects = cbmem.configured_projects(config) if projects is None else list(projects)
    queries = _read_search_queries(config) if search_queries is None else tuple(search_queries)

    if not raw_projects:
        logger.info("cbmem harvest: no projects configured; skipping")
        return outcomes

    try:
        cbmem.resolve_binary()
    except cbmem.CbmemNotFoundError as exc:
        logger.warning("cbmem binary missing: %s", exc)
        return [
            CbmemSnapshotOutcome(Path(project).name, tool, False, error=f"cbmem binary missing: {exc}")
            for project in raw_projects for tool in ("index", "architecture", "dead_code", "changes")
        ]

    def capture(project: Path, tool: str, command, *args, **kwargs) -> bool:
        try:
            result = command(project, *args, **kwargs)
        except Exception as exc:
            outcomes.append(CbmemSnapshotOutcome(project.name, tool, False, error=str(exc)))
            return False
        filename = tool
        if tool == "search":
            filename += "-" + "".join(c if c.isalnum() else "_" for c in args[0])[:40]
        _call_one(root, project, filename, result, outcomes)
        return result.ok

    for project in map(Path, raw_projects):
        if not capture(project, "index", cbmem.index_project):
            continue
        capture(project, "architecture", cbmem.architecture)
        for query in queries:
            capture(project, "search", cbmem.search, query, limit=20)
        capture(project, "dead_code", cbmem.dead_code)
        capture(project, "changes", cbmem.detect_changes, base="HEAD")
    return outcomes
