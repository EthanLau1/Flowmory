"""Typer CLI for flowmory."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import typer

from flowmory import __version__
from flowmory.harvest import (
    DEFAULT_LAUNCHD_LABEL,
    harvest_sources,
    load_schedule_bundle,
    render_source_groups,
    write_schedule_bundle,
)
from flowmory.compile import compile_raw_sources, render_compile_report
from flowmory.query import QueryReport, render_query_report, run_query, save_query_report
from flowmory.eval import packaged_eval_suite, render_eval_report, run_eval
from flowmory.audit import render_audit_report, run_audit
from flowmory.init_scaffold import DEFAULT_SOURCE_TYPES, init_wiki_tree
from flowmory.raw_tracker import run_raw_status, run_raw_sync
from flowmory.analysis import analyze_wiki, render_analysis_report, write_analysis_report
from flowmory.dashboard import write_dashboard_html
from flowmory.gateway import (
    DEFAULT_HOST as DEFAULT_GATEWAY_HOST,
    DEFAULT_PORT as DEFAULT_GATEWAY_PORT,
    serve_gateway,
)
from flowmory.export import render_export_report, write_ai_exports
from flowmory.review import build_review_report, render_review_report, write_review_page
from flowmory.schema import render_schema_report, validate_schema
from flowmory.profiles import DEFAULT_PROFILE, profile_choices
from flowmory.watch import render_watch_report, run_watch
from flowmory.structure import render_structure_text
from flowmory import cbmem as flowmory_cbmem
from flowmory.adapters import (
    render_adapter_report,
    write_global_adapters,
)
from flowmory.central_cli import register as register_central


app = typer.Typer(
    name="flowmory",
    help="Flowmory: init wiki trees, inspect knowledge graphs, query the wiki, harvest tool memory, and track raw/ drift",
    no_args_is_help=True,
)
raw_app = typer.Typer(help="Compare or sync raw/ with files.log")
sources_app = typer.Typer(help="Inspect configured tool-memory sources")
cbmem_app = typer.Typer(help="Query the codebase-memory graph for any indexed project")
app.add_typer(raw_app, name="raw")
app.add_typer(sources_app, name="sources")
app.add_typer(cbmem_app, name="cbmem")
register_central(app)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit(0)


@app.callback()
def cli(
    version: bool | None = typer.Option(
        None, "--version", "-V", callback=_version_callback, is_eager=True
    ),
    ) -> None:
    """flowmory — Flowmory CLI"""



@app.command("adapters")
def adapters_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to export adapters from",
        exists=False,
    ),
) -> None:
    """Write reusable Codex/Claude/Copilot/Kiro/Trae/Antigravity/MiniMax/shell adapter files."""
    root = root.resolve()
    report = write_global_adapters(root)
    typer.echo(render_adapter_report(report).rstrip())
    raise typer.Exit(0)



@app.command("install-global")
def install_global_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to install global adapters from",
        exists=False,
    ),
    home: Path | None = typer.Option(
        None,
        "--home",
        help="Override $HOME (used by tests). Defaults to Path.home().",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would be touched without writing anything.",
    ),
) -> None:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


@app.command("attach")
def attach_cmd(
    project: Path = typer.Argument(
        ...,
        help="Project directory that should read this flowmory",
        exists=False,
    ),
    root: Path = typer.Option(
        Path("."),
        "--root",
        help="Wiki root directory to attach from",
        exists=False,
    ),
) -> None:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


@sources_app.command("list")
def sources_list_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory with optional flowmory-sources.json",
        exists=False,
    ),
) -> None:
    """List default and configured tool-memory sources."""
    root = root.resolve()
    typer.echo(render_source_groups(root).rstrip())
    raise typer.Exit(0)


@cbmem_app.command("doctor")
def cbmem_doctor_cmd() -> None:
    """Check that `codebase-memory` is installed and healthy."""
    try:
        result = flowmory_cbmem.doctor()
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        typer.secho(
            "\nInstall hint:\n"
            "  curl -sSL -o /tmp/cbmem.tar.gz \\\n"
            "    https://github.com/DeusData/codebase-memory-mcp/releases/download/v0.8.1/codebase-memory-mcp-darwin-arm64.tar.gz\n"
            "  tar -xzf /tmp/cbmem.tar.gz -C ~/bin/\n"
            "  rm /tmp/cbmem.tar.gz && chmod +x ~/bin/codebase-memory-mcp\n"
            "  ln -sf ~/bin/codebase-memory-mcp ~/bin/cbmem\n"
            "Then retry: `flowmory cbmem doctor`",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(1) from exc
    typer.echo(flowmory_cbmem.render_doctor_report(result))
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("index")
def cbmem_index_cmd(
    project: Path = typer.Argument(
        ...,
        help="Project directory to index into the code graph",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Discard existing graph and re-index from scratch",
    ),
    timeout: float = typer.Option(
        600.0,
        "--timeout",
        help="Max seconds to wait for the indexer",
    ),
) -> None:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


@cbmem_app.command("index-status")
def cbmem_index_status_cmd(
    project: Path = typer.Argument(
        ...,
        help="Project directory whose graph status to report",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
) -> None:
    """Print the current indexing status of a project directory."""
    try:
        result = flowmory_cbmem.index_status(project)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.echo(result.stdout.rstrip() or "(no output)")
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("search")
def cbmem_search_cmd(
    project: Path = typer.Argument(
        ...,
        help="Indexed project directory to search",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
    symbol: str = typer.Argument(
        ...,
        help="Symbol name (function, class, route, etc.) to look up",
    ),
    limit: int = typer.Option(
        20,
        "--limit",
        min=1,
        max=200,
    ),
) -> None:
    """Search the code graph by symbol name."""
    if not flowmory_cbmem.is_indexed(project):
        typer.secho(
            f"{project} has no .codebase-memory/graph.db.zst — run `flowmory cbmem index {project}` first",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(2)
    try:
        result = flowmory_cbmem.search(project, symbol, limit=limit)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.echo(flowmory_cbmem.render_search_report(symbol, result))
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("architecture")
def cbmem_architecture_cmd(
    project: Path = typer.Argument(
        ...,
        help="Indexed project directory",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
) -> None:
    """One-call architecture summary: languages, packages, routes, hotspots."""
    if not flowmory_cbmem.is_indexed(project):
        typer.secho(
            f"{project} has no .codebase-memory/graph.db.zst — run `flowmory cbmem index {project}` first",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(2)
    try:
        result = flowmory_cbmem.architecture(project)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.echo(flowmory_cbmem.render_architecture_report(result))
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("trace")
def cbmem_trace_cmd(
    project: Path = typer.Argument(
        ...,
        help="Indexed project directory",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
    symbol: str = typer.Argument(
        ...,
        help="Symbol to start tracing from",
    ),
    depth: int = typer.Option(
        3,
        "--depth",
        min=1,
        max=10,
    ),
) -> None:
    """Follow call-graph edges out from a symbol."""
    if not flowmory_cbmem.is_indexed(project):
        typer.secho(
            f"{project} has no .codebase-memory/graph.db.zst — run `flowmory cbmem index {project}` first",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(2)
    try:
        result = flowmory_cbmem.trace_path(project, symbol, depth=depth)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.echo(flowmory_cbmem.render_trace_report(symbol, result))
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("changes")
def cbmem_changes_cmd(
    project: Path = typer.Argument(
        ...,
        help="Indexed git project directory",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
    base: str = typer.Option(
        "HEAD",
        "--base",
        help="Git ref to diff against (e.g. HEAD~1, main, v1.0.0)",
    ),
) -> None:
    """Map a git diff to affected symbols with risk classification."""
    if not flowmory_cbmem.is_indexed(project):
        typer.secho(
            f"{project} has no .codebase-memory/graph.db.zst — run `flowmory cbmem index {project}` first",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(2)
    try:
        result = flowmory_cbmem.detect_changes(project, base=base)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.echo(flowmory_cbmem.render_changes_report(result))
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("dead")
def cbmem_dead_cmd(
    project: Path = typer.Argument(
        ...,
        help="Indexed project directory",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
) -> None:
    """List symbols with no incoming callers (dead code candidates)."""
    if not flowmory_cbmem.is_indexed(project):
        typer.secho(
            f"{project} has no .codebase-memory/graph.db.zst — run `flowmory cbmem index {project}` first",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(2)
    try:
        result = flowmory_cbmem.dead_code(project)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.echo(flowmory_cbmem.render_dead_code_report(result))
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("query")
def cbmem_query_cmd(
    project: Path = typer.Argument(
        ...,
        help="Indexed project directory",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
    cypher: str = typer.Argument(
        ...,
        help="Cypher-like query string",
    ),
) -> None:
    """Run a Cypher-like graph query."""
    if not cypher or not cypher.strip():
        typer.secho(
            "Cypher / search string must be non-empty.",
            err=True,
            fg=typer.colors.RED,
        )
        raise typer.Exit(2)
    if not flowmory_cbmem.is_indexed(project):
        typer.secho(
            f"{project} has no .codebase-memory/graph.db.zst — run `flowmory cbmem index {project}` first",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(2)
    try:
        # The binary exposes `search_graph` for ad-hoc graph queries. Map the
        # Cypher-style string to a `search` call so the user keeps the
        # familiar `flowmory cbmem query` UX.
        result = flowmory_cbmem.search(project, cypher)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    except ValueError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(2) from exc
    typer.echo(flowmory_cbmem.render_query_report(result))
    raise typer.Exit(0 if result.ok else 1)


@cbmem_app.command("semantic")
def cbmem_semantic_cmd(
    project: Path = typer.Argument(
        ...,
        help="Indexed project directory",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
    query: str = typer.Argument(
        ...,
        help="Natural-language query for vector search",
    ),
    limit: int = typer.Option(
        10,
        "--limit",
        min=1,
        max=100,
    ),
) -> None:
    """Vector search over indexed symbols (bundled Nomic embeddings)."""
    if not flowmory_cbmem.is_indexed(project):
        typer.secho(
            f"{project} has no .codebase-memory/graph.db.zst — run `flowmory cbmem index {project}` first",
            err=True,
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(2)
    try:
        result = flowmory_cbmem.semantic_search(project, query, limit=limit)
    except flowmory_cbmem.CbmemNotFoundError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.echo(flowmory_cbmem.render_query_report(result))
    raise typer.Exit(0 if result.ok else 1)


@app.command("structure")
def structure_cmd(
    profile: str = typer.Option(
        DEFAULT_PROFILE,
        "--profile",
        "-p",
        case_sensitive=False,
        help=f"Wiki profile to describe: {', '.join(profile_choices())}",
    ),
) -> None:
    """Print the canonical wiki directory layout (what `flowmory init` creates)."""
    typer.echo(render_structure_text(profile.lower()).rstrip())


@app.command("analyze")
def analyze_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to inspect",
        exists=False,
    ),
    write: bool = typer.Option(
        False,
        "--write",
        help="Write the analysis report to wiki/insights/",
    ),
) -> None:
    """Inspect a wiki for hubs, orphans, broken links, and source drift."""
    root = root.resolve()
    analysis = analyze_wiki(root)
    report = render_analysis_report(analysis)
    typer.echo(report.rstrip())
    if write:
        out_path = write_analysis_report(root, analysis)
        typer.secho(f"Wrote analysis report to {out_path}", fg=typer.colors.GREEN)
    raise typer.Exit(0 if not analysis.errors else 1)


@app.command("query")
def query_cmd(
    question: str = typer.Argument(
        ...,
        help="Wiki question to answer from local pages",
    ),
    root: Path = typer.Option(
        Path("."),
        "--root",
        help="Wiki root directory to inspect",
        exists=False,
    ),
    mode: str = typer.Option(
        "standard",
        "--mode",
        case_sensitive=False,
        help="Query depth: quick, standard, deep, thesis, list",
    ),
    limit: int = typer.Option(
        6,
        "--limit",
        min=1,
        max=20,
        help="Maximum matches to return",
    ),
    save_as: str | None = typer.Option(
        None,
        "--save-as",
        help="Save the synthesized answer as wiki/insights/<slug>.md",
    ),
) -> None:
    """Query the wiki and optionally save the synthesis as an insight page."""
    root = root.resolve()
    mode_value = mode.lower()
    if mode_value not in {"quick", "standard", "deep", "thesis", "list"}:
        typer.secho("Invalid --mode. Use quick, standard, deep, thesis, or list.", err=True, fg=typer.colors.RED)
        raise typer.Exit(1)
    report: QueryReport = run_query(root, question, mode=mode_value, limit=limit)
    typer.echo(render_query_report(report).rstrip())
    if save_as:
        out_path = save_query_report(root, report, slug=save_as)
        typer.secho(f"Wrote query synthesis to {out_path}", fg=typer.colors.GREEN)


@app.command("harvest")
def harvest_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to inspect and refresh",
        exists=False,
    ),
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="Open the refreshed dashboard snapshot after harvest",
    ),
) -> None:
    """Harvest tool memory sources into raw/ and refresh wiki summaries."""
    root = root.resolve()
    outcome = harvest_sources(root)
    typer.secho(
        "Harvested "
        f"{len(outcome.captured)} snapshots, "
        f"{len(outcome.missing)} missing slots; "
        f"raw sync -> {outcome.sync_code}; "
        f"compiled pages -> {outcome.compiled_count}",
        fg=typer.colors.GREEN if outcome.sync_code == 0 else typer.colors.YELLOW,
    )
    typer.echo(f"Governance: {outcome.governance_page}")
    typer.echo(f"Snapshot: {outcome.snapshot_page}")
    typer.echo(f"Analysis: {outcome.analysis_report_path}")
    typer.echo(f"Dashboard: {outcome.dashboard_page}")
    if open_browser:
        import webbrowser

        webbrowser.open(outcome.dashboard_page.as_uri())
    raise typer.Exit(outcome.sync_code)


@app.command("watch")
def watch_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to monitor and refresh",
        exists=False,
    ),
    eval_suite: Path | None = typer.Option(
        None,
        "--eval-suite",
        help="Optional eval suite file (question | expected_slug)",
        exists=False,
    ),
    eval_mode: str = typer.Option(
        "standard",
        "--eval-mode",
        case_sensitive=False,
        help="Eval query mode: quick, standard, deep, thesis, list",
    ),
) -> None:
    """Advance passive source capture and publication without host maintenance."""
    root = root.resolve()
    suite = eval_suite.resolve() if eval_suite else packaged_eval_suite()
    mode_value = eval_mode.lower()
    if mode_value not in {"quick", "standard", "deep", "thesis", "list"}:
        typer.secho("Invalid --eval-mode. Use quick, standard, deep, thesis, or list.", err=True, fg=typer.colors.RED)
        raise typer.Exit(1)
    report = run_watch(root, eval_suite=suite, eval_mode=mode_value)
    typer.echo(render_watch_report(report).rstrip())
    raise typer.Exit(0 if report.audit.ok else 1)


@app.command("export")
def export_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to export",
        exists=False,
    ),
) -> None:
    """Write agent-consumable exports: llms.txt, llms-full.txt, and llms.json."""
    root = root.resolve()
    report = write_ai_exports(root)
    typer.echo(render_export_report(report).rstrip())
    raise typer.Exit(0)


@app.command("compile")
def compile_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to compile",
        exists=False,
    ),
) -> None:
    """Compile raw sources into deterministic summary pages."""
    root = root.resolve()
    report = compile_raw_sources(root)
    typer.echo(render_compile_report(report).rstrip())
    raise typer.Exit(0)


@app.command("schedule")
def schedule_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to prepare for automation",
        exists=False,
    ),
    label: str = typer.Option(
        DEFAULT_LAUNCHD_LABEL,
        "--label",
        help="Launchd label for the generated schedule bundle",
    ),
    load: bool = typer.Option(
        False,
        "--load",
        help="Retired native service installer; rejects before writing any bundle",
    ),
) -> None:
    """Prepare a 30-second passive service bundle inside the runtime only."""
    if load:
        raise PermissionError("E_HOST_WRITE_RETIRED")
    root = root.resolve()
    bundle = write_schedule_bundle(root, label=label)
    typer.secho(f"Wrote schedule script to {bundle.script_path}", fg=typer.colors.GREEN)
    typer.secho(f"Wrote schedule runner to {bundle.runner_path}", fg=typer.colors.GREEN)
    typer.secho(f"Wrote launch runner to {bundle.launch_runner_path}", fg=typer.colors.GREEN)
    typer.secho(f"Wrote launchd plist to {bundle.plist_path}", fg=typer.colors.GREEN)
    typer.secho(
        f"Installation target (not written): {bundle.launch_agents_plist_path}",
        fg=typer.colors.GREEN,
    )
    typer.secho(f"Runtime workspace is {bundle.runtime_root}", fg=typer.colors.GREEN)
    if load:
        load_schedule_bundle(bundle)
        typer.secho(f"Loaded launchd job {bundle.label}", fg=typer.colors.GREEN)


@app.command("schema")
def schema_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to validate",
        exists=False,
    ),
) -> None:
    """Validate controlled schema keys and allowed page types."""
    root = root.resolve()
    report = validate_schema(root)
    typer.echo(render_schema_report(report).rstrip())
    raise typer.Exit(0 if report.ok else 1)


@app.command("review")
def review_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to review",
        exists=False,
    ),
    write: bool = typer.Option(
        False,
        "--write",
        help="Write review queue page into wiki/review/",
    ),
) -> None:
    """Build a deterministic review queue from analysis + schema issues."""
    root = root.resolve()
    report = build_review_report(root)
    typer.echo(render_review_report(report).rstrip())
    if write:
        out_path = write_review_page(root, report)
        typer.secho(f"Wrote review queue page to {out_path}", fg=typer.colors.GREEN)
    raise typer.Exit(0 if not report.items else 1)


@app.command("eval")
def eval_cmd(
    suite: Path = typer.Argument(
        ...,
        help="Path to eval suite file: one case per line -> question | expected_slug",
        exists=False,
    ),
    root: Path = typer.Option(
        Path("."),
        "--root",
        help="Wiki root directory",
        exists=False,
    ),
    mode: str = typer.Option(
        "standard",
        "--mode",
        case_sensitive=False,
        help="Query depth: quick, standard, deep, thesis, list",
    ),
    limit: int = typer.Option(
        3,
        "--limit",
        min=1,
        max=20,
        help="Max matches per eval case",
    ),
) -> None:
    """Run a reproducible query eval suite against current wiki."""
    root = root.resolve()
    suite = suite.resolve()
    mode_value = mode.lower()
    if mode_value not in {"quick", "standard", "deep", "thesis", "list"}:
        typer.secho("Invalid --mode. Use quick, standard, deep, thesis, or list.", err=True, fg=typer.colors.RED)
        raise typer.Exit(1)
    report = run_eval(root, suite, mode=mode_value, limit=limit)
    typer.echo(render_eval_report(report).rstrip())
    raise typer.Exit(0 if report.pass_count == report.total else 1)


@app.command("audit")
def audit_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to audit",
        exists=False,
    ),
    eval_suite: Path | None = typer.Option(
        None,
        "--eval-suite",
        help="Optional eval suite file (question | expected_slug)",
        exists=False,
    ),
    eval_mode: str = typer.Option(
        "standard",
        "--eval-mode",
        case_sensitive=False,
        help="Eval query mode: quick, standard, deep, thesis, list",
    ),
) -> None:
    """Run unified health audit: analyze + schema + review + packaged eval."""
    root = root.resolve()
    suite = eval_suite.resolve() if eval_suite else packaged_eval_suite()
    mode_value = eval_mode.lower()
    if mode_value not in {"quick", "standard", "deep", "thesis", "list"}:
        typer.secho("Invalid --eval-mode. Use quick, standard, deep, thesis, or list.", err=True, fg=typer.colors.RED)
        raise typer.Exit(1)
    report = run_audit(root, eval_suite=suite, eval_mode=mode_value)
    typer.echo(render_audit_report(report).rstrip())
    raise typer.Exit(0 if report.ok else 1)


@app.command("dashboard")
def dashboard_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to inspect",
        exists=False,
    ),
    out: Path = typer.Option(
        Path("knowledge-digest.html"),
        "--out",
        help="Output HTML file for the desktop snapshot",
    ),
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="Open the generated snapshot in your default browser",
    ),
    serve: bool = typer.Option(
        False,
        "--serve",
        help="After writing the snapshot, launch a live wiki server and open it",
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Host to bind the live server to (only with --serve)",
    ),
    port: int = typer.Option(
        8765,
        "--port",
        help="Port to bind the live server to (only with --serve)",
    ),
) -> None:
    """Write a desktop-style HTML dashboard snapshot."""
    if serve:
        typer.secho("Legacy wiki serving is archived; use the two-entry web frontend.", fg=typer.colors.RED)
        raise typer.Exit(2)
    root = root.resolve()
    out_path = out.resolve()
    written = write_dashboard_html(root, out_path)
    typer.secho(f"Wrote dashboard snapshot to {written}", fg=typer.colors.GREEN)
    if open_browser:
        import webbrowser

        webbrowser.open(written.as_uri())
    raise typer.Exit(0)


def _detect_installer() -> str:
    """Return ``"uv"`` if uv is on PATH, else ``"pip"``."""
    if shutil.which("uv") is not None:
        return "uv"
    return "pip"


def _run(cmd: list[str]) -> int:
    """Run ``cmd`` and stream stdout/stderr. Return exit code."""
    typer.echo(f"$ {' '.join(cmd)}", err=True)
    result = subprocess.run(cmd, check=False)
    return result.returncode


def _pip_installer() -> list[str]:
    """Build the base install command for the active interpreter."""
    if _detect_installer() == "uv":
        return ["uv", "pip", "install", "--python", sys.executable]
    return [sys.executable, "-m", "pip", "install"]


@app.command("install")
def install_cmd(
    editable: bool = typer.Option(
        True,
        "--editable/--no-editable",
        help="Install the current repo as editable (pip install -e .)",
    ),
    user: bool = typer.Option(
        False,
        "--user",
        help="Install into the user site-packages",
    ),
    extra: list[str] = typer.Option(
        None,
        "--extra",
        help="Install optional extras (repeatable, e.g. --extra dev)",
    ),
    extras: str = typer.Option(
        None,
        "--extras",
        help="Install optional extras (comma-separated, e.g. --extras dev,cbmem)",
    ),
    uninstall: bool = typer.Option(
        False,
        "--uninstall",
        help="Uninstall the flowmory and lwiki packages (cleanup rename leftovers)",
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Verify that the `flowmory` console script is on PATH and importable",
    ),
    root: Path = typer.Argument(
        Path("."),
        help="Project root containing pyproject.toml",
        exists=False,
    ),
) -> None:
    """Install flowmory as a Python package and verify the `flowmory` entry point.

    The previous project name was ``lwiki``; this command also cleans up the
    legacy package if present. Use ``--check`` to verify the install without
    running pip.
    """
    root = root.resolve()
    if not (root / "pyproject.toml").is_file():
        typer.secho(
            f"No pyproject.toml found at {root}. Run from a flowmory project root.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    if check:
        script = shutil.which("flowmory")
        # First, verify the flowmory package imports under the current Python.
        rc = _run([sys.executable, "-c", "import flowmory; print(flowmory.__file__)"])
        if rc != 0:
            typer.secho(
                "flowmory package is not importable from the current Python.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1)
        if script is None:
            typer.secho(
                "`flowmory` console script is not on PATH. "
                "Add the venv's bin/ dir (e.g. `.venv/bin`) to PATH, "
                "or call `python -m flowmory.cli` instead.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(1)
        typer.secho(f"OK: flowmory → {script}", fg=typer.colors.GREEN)
        raise typer.Exit(0)

    if uninstall:
        for pkg in ("flowmory", "lwiki"):
            typer.echo(f"--- uninstalling {pkg} ---", err=True)
            if _detect_installer() == "uv":
                rc = _run(["uv", "pip", "uninstall", "--python", sys.executable, pkg])
            else:
                rc = _run([sys.executable, "-m", "pip", "uninstall", "-y", pkg])
            # pip/uv returns nonzero when the package isn't installed; that's fine.
            if rc not in (0, 1):
                raise typer.Exit(rc)
        typer.secho("Uninstall complete.", fg=typer.colors.GREEN)
        raise typer.Exit(0)

    cmd = _pip_installer()
    if editable:
        cmd.append("-e")
    cmd.append(".")
    if user:
        cmd.append("--user")

    # Combine --extra (repeatable) and --extras (csv).
    extra_list: list[str] = []
    if extra:
        extra_list.extend(extra)
    if extras:
        extra_list.extend(part.strip() for part in extras.split(",") if part.strip())
    extra_list = [e for e in {*extra_list} if e]
    if extra_list:
        # uv uses --extra, pip uses the [name] suffix on the target.
        if _detect_installer() == "uv":
            for e in extra_list:
                cmd.extend(["--extra", e])
        else:
            # For pip we have to mutate the trailing "." to ".[dev,cbmem]"
            idx = cmd.index(".")
            extras_spec = ",".join(extra_list)
            cmd[idx] = f".[{extras_spec}]"

    rc = _run(cmd)
    if rc != 0:
        raise typer.Exit(rc)

    # Cleanup the legacy entry-point silently. uv and pip disagree about
    # both argument order and whether a ``-y`` flag is needed (``uv pip
    # uninstall`` is always non-interactive; ``pip uninstall`` requires ``-y``
    # to bypass the confirmation prompt).
    if _detect_installer() == "uv":
        _run(["uv", "pip", "uninstall", "--python", sys.executable, "lwiki"])
    else:
        _run([sys.executable, "-m", "pip", "uninstall", "-y", "lwiki"])

    typer.secho(
        f"Installed flowmory {__version__} from {root}. Try `flowmory --version`.",
        fg=typer.colors.GREEN,
    )
    raise typer.Exit(0)


@app.command("serve", hidden=True)
def serve_cmd(
    root: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to serve",
        exists=False,
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Host to bind",
    ),
    port: int = typer.Option(
        8765,
        "--port",
        help="Port to bind",
    ),
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="Open the workspace in your default browser",
    ),
) -> None:
    """Run a local desktop-like workspace in the browser."""
    typer.secho("Legacy wiki serving is archived; use the two-entry web frontend.", fg=typer.colors.RED)
    raise typer.Exit(2)


@app.command("gateway")
def gateway_cmd(
    root: Path | None = typer.Argument(
        None,
        help="Flowmory data root (defaults to FLOWMORY_DATA_DIR / FLOWMORY_ROOT or current directory)",
    ),
    host: str = typer.Option(DEFAULT_GATEWAY_HOST, "--host", help="Host to bind"),
    port: int = typer.Option(DEFAULT_GATEWAY_PORT, "--port", help="Port to bind"),
) -> None:
    """Serve the JSON API and Web UI (see README.md)."""
    serve_gateway(root.resolve() if root is not None else None, host=host, port=port)


@raw_app.command("status")
def raw_status(
    raw: Path = typer.Argument(
        Path("raw"),
        help="Path to raw/ directory (often relative to wiki root)",
        exists=False,
    ),
) -> None:
    """Report new/modified/deleted files vs files.log (no write). Exit 1 if drift."""
    raw = raw.resolve()
    code, msg = run_raw_status(raw)
    typer.echo(msg)
    raise typer.Exit(code)


@raw_app.command("sync")
def raw_sync(
    raw: Path = typer.Argument(
        Path("raw"),
        help="Path to raw/ directory",
        exists=False,
    ),
) -> None:
    """Rewrite files.log to match raw/."""
    raw = raw.resolve()
    code, msg = run_raw_sync(raw)
    typer.echo(msg)
    raise typer.Exit(code)


@app.command("checkout")
def checkout_alias(
    raw: Path = typer.Argument(
        Path("raw"),
        help="Path to raw/ directory",
        exists=False,
    ),
) -> None:
    """Alias for `flowmory raw sync` (updates files.log)."""
    raw = raw.resolve()
    code, msg = run_raw_sync(raw)
    typer.echo(msg)
    raise typer.Exit(code)


@app.command("init")
def init_cmd(
    path: Path = typer.Argument(
        Path("."),
        help="Wiki root directory to create",
        exists=False,
    ),
    domain: str = typer.Option(
        "My Wiki",
        "--domain",
        "-d",
        help="One-line domain / purpose for AGENTS.md and overview",
    ),
    source_types: str = typer.Option(
        DEFAULT_SOURCE_TYPES,
        "--sources",
        "-s",
        help=f'Source types line for AGENTS.md (optional; default: "{DEFAULT_SOURCE_TYPES}")',
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite if wiki markers already exist (dangerous)",
    ),
    profile: str = typer.Option(
        DEFAULT_PROFILE,
        "--profile",
        "-p",
        case_sensitive=False,
        help=f"Wiki profile to scaffold: {', '.join(profile_choices())}",
    ),
) -> None:
    """Create a new wiki directory structure (INIT)."""
    root = path.resolve()
    try:
        init_wiki_tree(
            root,
            domain=domain,
            source_types=source_types,
            force=force,
            profile=profile.lower(),
        )
    except ValueError as e:
        typer.secho(str(e), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from e
    except FileExistsError as e:
        typer.secho(str(e), err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from e

    raw_dir = root / "raw"
    code, msg = run_raw_sync(raw_dir)
    typer.secho(f"Initialized wiki at {root}", fg=typer.colors.GREEN)
    typer.echo(msg)
    raise typer.Exit(code)


@app.command("observe")
def observe_cmd(
    root: Path = typer.Argument(Path(".")),
    interval: float = typer.Option(30.0, min=1.0),
    once: bool = typer.Option(False, "--once"),
) -> None:
    """Independently collect native files; never launch or require another tool."""
    import json
    import threading
    from flowmory import collection
    if once:
        result = collection.refresh(root)
        typer.echo(json.dumps(result))
        raise typer.Exit(0 if result['status'] == 'ok' and result.get('publication', {}).get('status') != 'error' else 1)
    stop = threading.Event()
    try:
        collection.observe(root, stop, interval=interval)
    except KeyboardInterrupt:
        stop.set()


@app.command("collection-read")
def collection_read_cmd(
    root: Path = typer.Argument(Path(".")),
    project_id: str | None = typer.Option(None),
    task_id: str | None = typer.Option(None),
    category: str | None = typer.Option(None),
    token_budget: int | None = typer.Option(None),
    release_id: str | None = typer.Option(None, help="Read an explicitly selected restored collection version."),
) -> None:
    """Read a scoped collection without modifying Flowmory or creating receipts."""
    from flowmory import collection
    packet = collection.read(root, project_id=project_id, task_id=task_id,
                             category=category, token_budget=token_budget, release_id=release_id)
    typer.echo(packet['markdown'] if packet['status'] == 'ok' else 'STOP: ' + packet['reason'])
    raise typer.Exit(0 if packet['status'] == 'ok' else 1)


@app.command("unified-read")
def unified_read_cmd(
    root: Path = typer.Argument(Path(".")),
    project_id: str | None = typer.Option(None),
    project_path: Path | None = typer.Option(None),
    task_id: str | None = typer.Option(None),
    category: str | None = typer.Option(None),
    token_budget: int | None = typer.Option(None),
) -> None:
    """Read workflow, memory and skills from one committed fusion release."""
    from flowmory.unified_products import read
    packet = read(root, project_id=project_id, project_path=str(project_path) if project_path is not None else None,
                  task_id=task_id, category=category, token_budget=token_budget)
    typer.echo(packet['markdown'] if packet['status'] == 'ok' else 'STOP: ' + packet['reason'])
    raise typer.Exit(0 if packet['status'] == 'ok' else 1)


@app.command("sync-project")
def sync_project_cmd(
    root: Path = typer.Option(Path("."), "--root", help="Flowmory data root directory"),
    project: Path | None = typer.Option(None, "--project", help="Single approved project directory to sync"),
    sync_all: bool = typer.Option(False, "--all", help="Sync all approved projects"),
    targets: str = typer.Option("AGENTS.md", "--targets", help="Comma-separated target files (e.g. AGENTS.md,CLAUDE.md)"),
    preview: bool = typer.Option(False, "--preview", help="Preview changes without writing files"),
    remove: bool = typer.Option(False, "--remove", help="Remove only the Flowmory managed block from target files"),
) -> None:
    """Sync a project's bounded workflow & memory brief into universal project entry files."""
    import json
    from flowmory.project_sync import (
        apply_project_sync,
        plan_project_sync,
        plan_remove_project_sync,
        remove_project_sync,
        sync_all_approved_projects,
    )

    target_tuple = tuple(part.strip() for part in targets.split(",") if part.strip())
    if not target_tuple:
        typer.secho("At least one target file is required.", err=True, fg=typer.colors.RED)
        raise typer.Exit(2)

    if remove:
        if project is None:
            typer.secho("--project is required with --remove.", err=True, fg=typer.colors.RED)
            raise typer.Exit(2)
        if preview:
            result = plan_remove_project_sync(root, project, targets=target_tuple)
            summary = {
                **result,
                "targets": [
                    {k: v for k, v in item.items() if k != "planned_content"}
                    for item in result["targets"]
                ],
            }
            typer.echo(json.dumps(summary, ensure_ascii=False, indent=2))
            raise typer.Exit(0)
        result = remove_project_sync(root, project, targets=target_tuple)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        raise typer.Exit(0)

    if sync_all:
        if preview:
            typer.secho("--preview cannot be combined with --all.", err=True, fg=typer.colors.RED)
            raise typer.Exit(2)
        result = sync_all_approved_projects(root, targets=target_tuple)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        raise typer.Exit(0 if result["blocked"] == 0 else 1)

    if project is None:
        typer.secho("Provide --project <path> or --all.", err=True, fg=typer.colors.RED)
        raise typer.Exit(2)

    result = (
        plan_project_sync(root, project, targets=target_tuple)
        if preview
        else apply_project_sync(root, project, targets=target_tuple)
    )
    if preview and "targets" in result:
        summary = {
            **result,
            "targets": [
                {k: v for k, v in item.items() if k != "planned_content"}
                for item in result["targets"]
            ],
        }
        typer.echo(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    raise typer.Exit(0 if result.get("status") in {"ready", "synced", "unchanged"} else 1)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
