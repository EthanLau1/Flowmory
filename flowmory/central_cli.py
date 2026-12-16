"""Commands mounted under ``flowmory hub`` by ``flowmory.cli``."""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Optional

import typer

from flowmory.state_io import now_iso


def wiki_arg(help_text: str = "Wiki root."):
    return typer.Argument(Path("."), help=help_text, exists=False)


def usage_error(message: str, *, color: str = typer.colors.RED) -> typer.Exit:
    typer.secho(message, err=True, fg=color)
    return typer.Exit(2)


def wiki_option():
    return typer.Option(Path("."), "--root", help="Wiki root.")


def json_option():
    return typer.Option(False, "--json", help="Emit JSON only.")


def discovery_home():
    return typer.Option(None, "--home", help="Override the tool discovery home.")


def _project_id_option():
    return typer.Option(..., "--project-id", "-p")


def _handoff_id_option():
    return typer.Option(..., "--handoff-id")


def echo_json(value: object) -> None:
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2))


class _HubGroup(typer.core.TyperGroup):
    def invoke(self, ctx):
        from flowmory.runtime_lock import RuntimeBusyError

        try:
            return super().invoke(ctx)
        except RuntimeBusyError as exc:
            typer.secho(str(exc), err=True, fg=typer.colors.YELLOW)
            raise typer.Exit(75) from exc


hub_app = typer.Typer(
    name="hub",
    cls=_HubGroup,
    help="Central hub: events, ingest, context, promote, insights, health",
    no_args_is_help=True,
)
tools_app = typer.Typer(help="List registered tools and their real collectors.", no_args_is_help=True)
behavior_app = typer.Typer(help="Show and verify the canonical GLOBAL.md contract.", no_args_is_help=True)
handoff_app = typer.Typer(help="Create and inspect cross-tool task handoffs.", no_args_is_help=True)
federation_app = typer.Typer(help="Compile and restore the unified native-memory release.", no_args_is_help=True)
hub_app.add_typer(tools_app, name="tools")
hub_app.add_typer(behavior_app, name="behavior")
hub_app.add_typer(handoff_app, name="handoff")
hub_app.add_typer(federation_app, name="federation")


@tools_app.command("list")
def tools_list_cmd(
    root: Path = wiki_option(),
    home: Path | None = discovery_home(),
    json_output: bool = json_option(),
) -> None:
    _show_tools(root, home, json_output, probe=False)


@tools_app.command("probe")
def tools_probe_cmd(
    root: Path = wiki_option(),
    home: Path | None = discovery_home(),
    json_output: bool = json_option(),
) -> None:
    """Probe discovery and collector availability without claiming proof."""

    _show_tools(root, home, json_output, probe=True)


def _show_tools(root: Path, home: Path | None, json_output: bool, *, probe: bool) -> None:
    from flowmory import hub_service

    rows = hub_service.list_tools(root.resolve(), home=home.resolve() if home else None)
    if json_output:
        echo_json(rows)
        return
    for row in rows:
        host_status = str((row.get("host_probe") or {}).get("status") or "unknown")
        if not probe:
            collectors = ", ".join(row["collector_modules"]) or "hook/lifecycle"
            typer.echo(
                f"- {row['tool_id']}: {row['coverage_status']} "
                f"host={host_status}; {row['status_reason']} "
                f"[{collectors} ({row['capture_mode']})]"
            )
            continue
        discovered = "discovered" if row["discovered"] else "not-discovered"
        importable = (
            "collector-ready"
            if row["collector_status"] == "ready"
            else "collector-missing"
            if row["collector_status"] == "missing"
            else row["capture_mode"]
        )
        typer.echo(
            f"- {row['tool_id']}: {discovered}, {importable}, "
            f"host={host_status}, coverage={row['coverage_status']}; "
            f"{row['status_reason']}"
        )


@hub_app.command("coverage")
def coverage_cmd(
    root: Path = wiki_option(),
    tool: str | None = typer.Option(None, "--tool"),
    project_id: str | None = typer.Option(None, "--project-id"),
    json_output: bool = json_option(),
) -> None:
    from flowmory import hub_service

    payload = hub_service.coverage_report(root.resolve(), tool=tool, project_id=project_id)
    if json_output:
        echo_json(payload)
        return
    for tool_id, row in payload.items():
        gap = ", ".join(row.get("gaps") or ())
        typer.echo(f"- {tool_id}: {row['status']}" + (f" ({gap})" if gap else ""))


@behavior_app.command("show")
def behavior_show_cmd(
    root: Path = wiki_option(),
    json_output: bool = json_option(),
) -> None:
    from flowmory import hub_service

    payload = hub_service.behavior_show(root.resolve())
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2) if json_output else payload.get("text", ""))


@behavior_app.command("verify")
def behavior_verify_cmd(
    root: Path = wiki_option(),
    expected_sha256: str | None = typer.Option(None, "--sha256"),
) -> None:
    from flowmory import hub_service

    payload = hub_service.behavior_verify(root.resolve(), expected_sha256=expected_sha256)
    echo_json(payload)
    if not payload["valid"]:
        raise typer.Exit(1)


@behavior_app.command("sync", help="Synchronize a reviewed behavior contract into a runtime snapshot.")
@behavior_app.command("snapshot")
def behavior_snapshot_cmd(
    source: Path = typer.Option(Path("GLOBAL.md"), "--source", help="Human-reviewed GLOBAL.md."),
    root: Path = typer.Option(Path("."), "--root", help="Runtime data root."),
) -> None:
    """Create a versioned runtime snapshot without changing GLOBAL.md."""

    from flowmory import behavior_contract

    source_path = source.expanduser()
    if not source_path.is_absolute():
        source_path = (Path.cwd() / source_path).resolve()
    target = behavior_contract.write_snapshot(root.resolve(), source_path)
    echo_json({"snapshot": str(target), **behavior_contract.verify(root.resolve())})


behavior_sync_cmd = behavior_snapshot_cmd


@hub_app.command("analyze")
def analyze_pending_cmd(
    root: Path = wiki_option(),
    pending: bool = typer.Option(False, "--pending", help="Process pending candidates."),
) -> None:
    from flowmory import hub_service

    if not pending:
        typer.echo("pass --pending to process optional analysis candidates")
        raise typer.Exit(2)
    echo_json(hub_service.analyze_pending(root.resolve()))


@hub_app.command("review-analysis")
def review_analysis_cmd(
    candidate_id: str = typer.Argument(..., help="Analysis candidate id."),
    decision: str = typer.Option(..., "--decision", help="accept | reject | promote"),
    root: Path = wiki_option(),
) -> None:
    """Review one validated compiler result without auto-promoting it."""

    from flowmory import hub_service

    try:
        payload = hub_service.review_analysis(
            root.resolve(), candidate_id, decision=decision
        )
    except (FileNotFoundError, ValueError) as exc:
        raise usage_error(str(exc)) from exc
    echo_json(payload)


@federation_app.command("compile")
def federation_compile_cmd(
    root: Path = wiki_option(),
) -> None:
    """Compile current Codex/OpenCode native memory into one release."""

    from flowmory import memory_federation as flowmory_memory_federation

    echo_json(flowmory_memory_federation.compile_federated_memory(root.resolve()))


@federation_app.command("restore")
def federation_restore_cmd(
    release_id: str = typer.Argument(..., help="Previously generated release id."),
    root: Path = wiki_option(),
) -> None:
    """Restore a previous unified-memory release."""

    from flowmory import memory_federation as flowmory_memory_federation

    echo_json(flowmory_memory_federation.restore_federated_release(root.resolve(), release_id))


@hub_app.command("promote-analysis")
def promote_analysis_cmd(
    candidate_id: str = typer.Argument(..., help="Accepted analysis candidate id."),
    root: Path = wiki_option(),
) -> None:
    """Explicitly promote one accepted candidate through stable evidence gates."""

    from flowmory import hub_service

    try:
        payload = hub_service.promote_analysis(root.resolve(), candidate_id)
    except (FileNotFoundError, ValueError) as exc:
        raise usage_error(str(exc)) from exc
    echo_json(payload)


@hub_app.command("verify-cycle")
def verify_cycle_cmd(
    cycle_id: str = typer.Argument("", help="Cycle id, or a data root to verify its latest receipt."),
    root: Path = wiki_option(),
    strict: bool = typer.Option(False, "--strict"),
) -> None:
    from flowmory import hub_service

    effective_root = root.resolve()
    if cycle_id and Path(cycle_id).is_dir() and str(root) == ".":
        effective_root = Path(cycle_id).resolve()
        from flowmory.cycle_receipt import load_last_attempt, load_latest

        latest = load_latest(effective_root) or load_last_attempt(effective_root) or {}
        cycle_id = str(latest.get("cycle_id") or latest.get("receipt_id") or "")
    if not cycle_id:
        raise usage_error('No cycle id or latest receipt found.')
    payload = hub_service.verify_cycle(effective_root, cycle_id, strict=strict)
    echo_json(payload)
    if not payload["valid"]:
        raise typer.Exit(1)


@handoff_app.command("create")
def handoff_create_nested_cmd(
    project_id: str = _project_id_option(),
    task_id: str = typer.Option(..., "--task-id", "-t"),
    objective: str = typer.Option("", "--objective", "-o"),
    current_state: str = typer.Option("", "--current-state", "-s"),
    source_tool: str = typer.Option("codex", "--source-tool"),
    supersedes: str | None = typer.Option(None, "--supersedes"),
    next_action: str = typer.Option("", "--next-action"),
    root: Path = typer.Option(Path("."), "--root"),
) -> None:
    handoff_create_cmd(project_id, task_id, objective, current_state, source_tool, supersedes, next_action, root)


@handoff_app.command("current")
def handoff_current_nested_cmd(
    project_id: str = _project_id_option(),
    root: Path = typer.Option(Path("."), "--root"),
) -> None:
    handoff_current_cmd(project_id, root)


@handoff_app.command("ack")
def handoff_ack_nested_cmd(
    handoff_id: str = _handoff_id_option(),
    target_tool: str = typer.Option(..., "--target-tool"),
    root: Path = typer.Option(Path("."), "--root"),
) -> None:
    handoff_ack_cmd(handoff_id, target_tool, root)


@handoff_app.command("close")
def handoff_close_nested_cmd(
    handoff_id: str = _handoff_id_option(),
    root: Path = typer.Option(Path("."), "--root"),
) -> None:
    handoff_close_cmd(handoff_id, root)


def _read_stdin() -> str:
    data = sys.stdin.read()
    return data if data is not None else ""


@hub_app.command("record")
def record_cmd(
    payload: Optional[str] = typer.Argument(
        None,
        help='JSON event payload (omit to read JSON from stdin). E.g. \'{"tool":"shell","task":"..."}\'',
    ),
    tool: str | None = typer.Option(None, "--tool", help="Tool name (default: shell if not in payload)."),
    project_path: str | None = typer.Option(None, "--project", "-p", help="Project path (default: cwd)."),
    project_id_value: str | None = typer.Option(
        None, "--project-id", help="Project id (skip auto-resolution)."
    ),
    task: str | None = typer.Option(None, "--task", help="Short task description."),
    event_type: str = typer.Option(
        "workflow_observation",
        "--type",
        help="Event type (default workflow_observation).",
    ),
    importance: str = typer.Option(
        "project", "--importance", help="scratch | project | cross_project | global"
    ),
    decision: list[str] = typer.Option(None, '--decision', help='Repeatable decision entry.'),
    change: list[str] = typer.Option(None, '--change', help='Repeatable change entry.'),
    verification: list[str] = typer.Option(None, '--verification', help='Repeatable verification entry.'),
    tag: list[str] = typer.Option(None, "--tag", help="Repeatable tag."),
    session_id: str | None = typer.Option(None, "--session-id", help="Session id."),
    confidence: float | None = typer.Option(None, "--confidence", help="Confidence 0..1"),
    root: Path = typer.Option(Path("."), "--root", help="Wiki root.", exists=False),
) -> None:
    """Submit a work event into ``raw/events/inbox/``."""

    from flowmory import hub_service

    root = root.resolve()

    # Explicit JSON wins. Direct flags must never block on stdin.
    source = ""
    if payload is None and not (tool or project_path or task):
        if sys.stdin.isatty():
            raise usage_error("either --tool + --project, or a JSON payload/stdin is required")
        payload = _read_stdin()
        source = " from stdin"
        if not payload.strip():
            raise usage_error("empty stdin; nothing recorded (pass --tool/--project or pipe JSON)",
                              color=typer.colors.YELLOW)

    try:
        parsed = json.loads(payload) if payload is not None else {}
    except json.JSONDecodeError as exc:
        raise usage_error(f"invalid JSON{source}: {exc}")
    if not isinstance(parsed, dict):
        parsed = {}

    for key, value in (("tool", tool), ("project_path", project_path),
                       ("project_id", project_id_value), ("task", task)):
        if value:
            parsed[key] = value
    for key, items in (("decisions", decision), ("changes", change),
                       ("verification", verification), ("tags", tag)):
        if items:
            parsed.setdefault(key, []).extend(items)
    if session_id:
        parsed["session_id"] = session_id
    if confidence is not None:
        parsed["confidence"] = confidence

    parsed.setdefault("event_type", event_type)
    parsed.setdefault("importance", importance)
    parsed.setdefault("privacy", "sanitized")
    parsed.setdefault("event_id", str(uuid.uuid4()))
    parsed.setdefault("timestamp", now_iso())
    parsed.setdefault("tool", "shell")
    if not parsed.get("project_path"):
        parsed["project_path"] = os.getcwd()

    try:
        result = hub_service.record_event(root, parsed, receipt_source="cli-record")
    except ValueError as exc:
        raise usage_error(f'invalid event: {exc}') from exc
    typer.secho(f"recorded -> {result['path']}", fg=typer.colors.GREEN)
    for warning in result.get("warnings", []):
        typer.secho(warning, err=True, fg=typer.colors.YELLOW)


@hub_app.command("ingest")
def ingest_cmd(
    root: Path = wiki_arg(),
    no_lock: bool = typer.Option(False, "--no-lock", help="Skip lockfile acquisition."),
    promote: bool = typer.Option(
        False,
        "--promote",
        help="Evaluate legacy candidates after ingest; never write global memory.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose output."),
) -> None:
    """Ingest events; the legacy ``--promote`` flag is observation-only."""

    from flowmory import ingest as flowmory_ingest

    report = flowmory_ingest.run(
        root.resolve(),
        with_lock=not no_lock,
        auto_promote=promote,
    )
    typer.echo(report.render())
    if report.processed:
        for event_id in report.processed:
            if verbose:
                typer.echo(f"processed: {event_id}")
    if report.rejected:
        for event_id, reason in report.rejected:
            typer.echo(f"rejected: {event_id} ({reason})")
    if report.failed:
        for event_id, reason in report.failed:
            typer.echo(f"failed:   {event_id} ({reason})")
    if report.failed:
        raise typer.Exit(3)
    if report.rejected:
        raise typer.Exit(2)
    raise typer.Exit(0)


@hub_app.command("context")
def context_cmd(
    tool: str = typer.Option(..., "--tool", help="Tool name (e.g. claude-code)."),
    project: Path | None = typer.Option(
        None, "--project", "-p", help="Project path for project memory lookup."
    ),
    format: str = typer.Option("markdown", "--format", help="markdown | json"),
    limit: int = typer.Option(6, "--limit", min=1, max=20),
    layer: str = typer.Option('project', '--layer', help='rules | project | evidence'),
    question: str | None = typer.Option(None, '--question', help='Required for evidence retrieval.'),
    token_budget: int | None = typer.Option(None, '--token-budget', min=256, max=32768),
    root: Path = wiki_arg(),
) -> None:
    """Render the per-tool context (markdown or json)."""

    from flowmory import hub_service

    if format not in {"markdown", "json"}:
        raise usage_error('--format must be markdown or json')
    report, _receipt = hub_service.context_for_tool(
        root.resolve(), tool=tool, project_path=project, limit=limit,
        layer=layer, question=question, token_budget=token_budget,
    )
    if format == "json":
        echo_json(report.data)
    else:
        typer.echo(report.markdown)
    if report.data['delivery']['status'] == 'blocked':
        raise usage_error(report.data['delivery']['reason'])


def _parse_handoff(raw: str | None) -> dict[str, object] | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise usage_error(f'--handoff-json must be valid JSON: {exc}') from exc
    if not isinstance(payload, dict):
        raise usage_error('--handoff-json must be a JSON object')
    return payload


@hub_app.command("lifecycle")
def lifecycle_cmd(
    phase: str = typer.Argument(..., help="start | stop"),
    tool: str = typer.Option(..., "--tool", help="Tool name."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Current project path."),
    session_id: str | None = typer.Option(None, "--session-id", help="Host session id."),
    task_id: str | None = typer.Option(None, "--task-id", help="Structured task identity."),
    task: str | None = typer.Option(None, "--task", help="Sanitized end summary."),
    handoff_json: str | None = typer.Option(
        None,
        "--handoff-json",
        help="Bounded structured handoff summary JSON; raw prompts are not accepted as handoff state.",
    ),
    source: str = typer.Option(
        "watcher-observed",
        "--source",
        help="Receipt source; native-hook is reserved for a real host integration.",
    ),
    root: Path = typer.Option(Path("."), "--root", help="Wiki root.", exists=False),
) -> None:
    """Handle a native lifecycle boundary with a canonical project root."""

    from flowmory import lifecycle as flowmory_lifecycle
    from flowmory.capability_proof import PROOF_RECEIPT_SOURCES

    if phase not in {"start", "stop"}:
        raise usage_error('phase must be start or stop')
    if source in PROOF_RECEIPT_SOURCES:
        typer.secho(
            "proof sources require a verified host integration; use `flowmory hub bridge` "
            "with host_proof or keep this command observation-only",
            err=True,
            fg=typer.colors.RED,
        )
        raise typer.Exit(2)
    if phase == "start":
        result = flowmory_lifecycle.start(
            root,
            tool=tool,
            project_path=project,
            session_id=session_id,
            task_id=task_id,
            source=source,
        )
        typer.echo(result.context_markdown)
        return
    handoff_summary = _parse_handoff(handoff_json)
    result = flowmory_lifecycle.stop(
        root,
        tool=tool,
        project_path=project,
        session_id=session_id,
        task_id=task_id,
        task=task,
        handoff_summary=handoff_summary,
        source=source,
    )
    typer.echo(f"lifecycle stop -> {result.event_path}")
    if result.handoff_created:
        typer.echo(f"handoff created -> {result.handoff_id}")
    if result.warning:
        typer.secho(result.warning, err=True, fg=typer.colors.YELLOW)


@hub_app.command("bridge")
def bridge_cmd(
    request: str | None = typer.Argument(
        None,
        help="Versioned JSON request; omit it to read one JSON object from stdin.",
    ),
    output: str = typer.Option(
        "json",
        "--output",
        help="json for the machine contract, or markdown for direct Context delivery.",
    ),
    root: Path = typer.Option(Path("."), "--root", help="Wiki root.", exists=False),
) -> None:
    """Run the shared JSON session bridge used by IDEs and CLIs."""

    from flowmory import session_bridge

    raw = request
    if raw is None:
        if sys.stdin.isatty():
            raise usage_error('bridge request is required')
        raw = sys.stdin.read()
    if output not in {"json", "markdown"}:
        raise usage_error('--output must be json or markdown')
    try:
        parsed = json.loads(raw)
        result = session_bridge.dispatch(
            root.resolve(),
            parsed,
            trusted_host=os.environ.get("FLOWMORY_HOST_BRIDGE") == "1",
        )
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise usage_error(f'invalid bridge request: {exc}') from exc
    if output == "markdown":
        if result["phase"] not in {"context", "start"}:
            raise usage_error('--output markdown is only valid for context or start')
        typer.echo(result.get("context_markdown", ""))
        if result.get('status') == 'blocked':
            typer.secho('STOP: important rules could not be delivered. Check rule sources and the context token budget.', err=True)
            raise typer.Exit(2)
        return
    echo_json(result)
    if result.get('status') == 'blocked':
        raise typer.Exit(2)


@hub_app.command("bridge-stop")
def bridge_stop_cmd(
    tool: str = typer.Option(..., "--tool", help="Registered tool name."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Current project path."),
    session_id: str | None = typer.Option(None, "--session-id", help="Host session id."),
    task_id: str | None = typer.Option(None, "--task-id", help="Structured task identity."),
    task: str | None = typer.Option(None, "--task", help="Sanitized end summary."),
    handoff_json: str | None = typer.Option(
        None,
        "--handoff-json",
        help="Bounded structured handoff summary JSON; raw prompts are not accepted.",
    ),
    source: str = typer.Option(
        "watcher-observed",
        "--source",
        help="Receipt source; native-hook is reserved for a real host integration.",
    ),
    root: Path = typer.Option(Path("."), "--root", help="Wiki root.", exists=False),
) -> None:
    """Submit a structured stop through the shared JSON Session Bridge.

    This is a shell-friendly convenience wrapper. The canonical business
    contract remains ``flowmory hub bridge`` and the legacy lifecycle command is
    compatibility-only.
    """

    from flowmory import session_bridge
    from flowmory.capability_proof import PROOF_RECEIPT_SOURCES

    if source in PROOF_RECEIPT_SOURCES:
        typer.secho(
            "bridge-stop cannot claim a proof source without host_proof; "
            "use `flowmory hub bridge` from the host integration",
            err=True,
            fg=typer.colors.RED,
        )
        raise typer.Exit(2)
    handoff = _parse_handoff(handoff_json)

    request: dict[str, object] = {
        "phase": "stop",
        "tool": tool,
        "project_path": str(project),
        "source": source,
    }
    if session_id:
        request["session_id"] = session_id
    if task_id:
        request["task_id"] = task_id
    if task:
        request["task"] = task
    if handoff is not None:
        request["handoff"] = handoff

    try:
        result = session_bridge.dispatch(root.resolve(), request)
    except (TypeError, ValueError) as exc:
        raise usage_error(f'invalid bridge stop request: {exc}') from exc
    echo_json(result)


@hub_app.command("bridge-contract")
def bridge_contract_cmd(
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project path."),
    root: Path = typer.Option(Path("."), "--root", help="Wiki root.", exists=False),
    simulate: bool = typer.Option(
        False,
        "--simulate",
        help="Required: run an isolated contract check without claiming host proof.",
    ),
) -> None:
    """Exercise the bridge for each registered tool in simulation mode only."""

    from flowmory import session_bridge

    if not simulate:
        raise usage_error('refusing live bridge-contract run; pass --simulate with a temporary root')
    result = session_bridge.simulate_registry_contract(root.resolve(), project.resolve())
    echo_json(result)
    if not result["all_contracts_pass"]:
        raise typer.Exit(1)


@hub_app.command("promote")
def promote_cmd(
    root: Path = wiki_arg(),
    scan: bool = typer.Option(False, "--scan", help="Scan processed events first."),
    auto: bool = typer.Option(False, "--auto", help="Run promotion directly."),
) -> None:
    """Scan legacy insight candidates without bypassing review.

    ``--scan`` remains a read/derived-candidate compatibility operation.
    The old ``--auto`` writer is retired; global memory can only be written
    through ``hub review-analysis`` followed by ``hub promote-analysis``.
    """

    from flowmory import insights as flowmory_insights, promote as flowmory_promote

    root = root.resolve()
    if auto:
        raise usage_error('legacy --auto is disabled; use hub review-analysis and hub promote-analysis')
    if not scan and not auto:
        raise usage_error('pass --scan and/or --auto', color=typer.colors.YELLOW)
    events = flowmory_insights.load_processed_events(root)
    candidates = flowmory_insights.collect_candidates(events)
    if not candidates:
        typer.echo("(no candidates)")
        raise typer.Exit(0)
    if scan:
        paths = flowmory_insights.write_candidates(root, candidates)
        for path in paths:
            typer.echo(f"candidates -> {path.relative_to(root)}")
    if auto:
        decisions, leftovers = flowmory_promote.auto_promote_all(root, candidates, events)
        for decision in decisions:
            if decision.approved and decision.target_path is not None:
                typer.echo(f"promoted: {decision.target_path.relative_to(root)}")
            else:
                typer.echo(
                    f"rejected: {decision.insight_title} ({'; '.join(decision.reasons)})"
                )
        if leftovers:
            flowmory_insights.write_candidates(root, leftovers)


@hub_app.command("insights")
def insights_cmd(
    root: Path = wiki_arg(),
    limit: int = typer.Option(8, "--limit", min=1, max=20),
) -> None:
    """List the latest insight-candidate pages under ``wiki/review/``."""

    review_dir = root.resolve() / "wiki" / "review"
    if not review_dir.is_dir():
        typer.echo("(no candidates yet)")
        raise typer.Exit(0)
    files = sorted(review_dir.glob("candidates-*.md"))[-limit:]
    for path in files:
        typer.echo(f"- {path}")


@hub_app.command("health")
def health_cmd(
    root: Path = wiki_arg(),
    json_output: bool = json_option(),
    strict: bool = typer.Option(True, "--strict/--no-strict", help="Require a fresh successful full cycle."),
) -> None:
    """Health snapshot: infrastructure, data flow, quality."""

    from flowmory import health as flowmory_health

    snapshot = flowmory_health.collect_and_write(root.resolve(), strict=strict)
    if json_output:
        echo_json(snapshot.to_dict())
    else:
        typer.echo(snapshot.render())
    if snapshot.status == flowmory_health.STATUS_FAILED:
        raise typer.Exit(2)
    if snapshot.status == flowmory_health.STATUS_DEGRADED:
        raise typer.Exit(1)


@hub_app.command("closure")
def closure_cmd(
    root: Path = wiki_arg(),
    source_root: Path | None = typer.Option(None, "--source-root", help="Source package root."),
    runtime_root: Path | None = typer.Option(None, "--runtime-root", help="Runtime package root."),
    json_output: bool = json_option(),
) -> None:
    """Check whether the latest loop has enough evidence to close."""

    from flowmory import closure as flowmory_closure

    report = flowmory_closure.check_closure(
        root.resolve(),
        source_root=source_root.resolve() if source_root else None,
        runtime_root=runtime_root.resolve() if runtime_root else None,
    )
    if json_output:
        payload = {
            "status": report.status,
            "checks": report.checks,
            "failed_checks": report.failed_checks,
            "degraded_checks": report.degraded_checks,
        }
        echo_json(payload)
    else:
        typer.echo(f"# Flowmory Closure - {report.status}")
        for name, status in report.checks.items():
            typer.echo(f"- {name}: {status}")
        if report.failed_checks:
            typer.echo(f"- failed_checks: {', '.join(report.failed_checks)}")
        if report.degraded_checks:
            typer.echo(f"- degraded_checks: {', '.join(report.degraded_checks)}")
    if report.status == "blocked":
        raise typer.Exit(2)
    if report.status == "degraded":
        raise typer.Exit(1)


@hub_app.command("capabilities")
def capabilities_cmd(
    root: Path = wiki_arg(),
    json_output: bool = json_option(),
) -> None:
    """Probe installed adapters and verified tool read/write receipts."""

    from flowmory import capabilities as flowmory_capabilities

    payload = flowmory_capabilities.probe(root.resolve())
    if json_output:
        echo_json(payload)
        return
    typer.echo("# Flowmory Tool Capabilities")
    for tool, result in payload.items():
        typer.echo(f"- {tool}: {result['status']}")


@hub_app.command("run-cycle")
def run_cycle_cmd(
    root: Path = wiki_arg(),
) -> None:
    """Run one passive collection refresh and report its exit status."""

    from flowmory.collection import run_refresh

    raise typer.Exit(run_refresh(root.resolve()))


@hub_app.command("receipt")
def receipt_cmd(
    tool: str = typer.Option(..., "--tool"),
    direction: str = typer.Option(..., "--direction", help="read or write"),
    project_id: str | None = typer.Option(None, "--project-id"),
    source: str = typer.Option("watcher-observed", "--source", help="Proof source or observation source."),
    evidence_path: str = typer.Option("", "--evidence-path", help="Evidence path for a qualifying proof receipt."),
    operation_id: str = typer.Option("", "--operation-id", help="Unique operation id for a qualifying proof receipt."),
    detail: str = typer.Option("", "--detail"),
    root: Path = wiki_arg(),
) -> None:
    """Record a verified tool read/write receipt."""

    from flowmory import capabilities as flowmory_capabilities
    from flowmory.capability_proof import PROOF_RECEIPT_SOURCES

    if source in PROOF_RECEIPT_SOURCES:
        raise usage_error('refusing direct proof receipt: use the real host bridge with host_proof; CLI receipt is observation-only')

    result = flowmory_capabilities.record(
        root.resolve(),
        tool=tool,
        direction=direction,
        project_id=project_id,
        source=source,
        evidence_path=evidence_path,
        operation_id=operation_id,
        detail=detail,
    )
    typer.echo(json.dumps(result, ensure_ascii=False))


@hub_app.command("retain")
def retain_cmd(
    task: str = typer.Option(..., "--task"),
    project: str = typer.Option(..., "--project"),
    tool: str = typer.Option("shell", "--tool"),
    event_type: str = typer.Option("workflow_observation", "--type"),
    root: Path = wiki_arg(),
) -> None:
    """Retain one structured work observation for later ingest."""

    from flowmory import memory_api as flowmory_memory_api

    result = flowmory_memory_api.retain(root.resolve(), tool=tool, project_path=project, task=task, event_type=event_type)
    typer.echo(json.dumps({
        "path": result["path"], "project_id": result["project_id"],
        "receipt": result.get("receipt"), "warnings": result.get("warnings", []),
    }, ensure_ascii=False))


@hub_app.command("recall")
def recall_cmd(
    question: str = typer.Argument(...),
    project: str | None = typer.Option(None, "--project"),
    limit: int = typer.Option(6, "--limit", min=1, max=20),
    mode: str = typer.Option("compact", "--mode", help="compact | deep"),
    format: str = typer.Option("json", "--format", help="json | markdown"),
    root: Path = wiki_arg(),
) -> None:
    """Recall source-backed memory with progressive deterministic retrieval."""

    from flowmory import memory_api as flowmory_memory_api
    from flowmory.recall import render_recall_packet

    if format not in {"json", "markdown"}:
        raise usage_error('--format must be json or markdown')
    result = flowmory_memory_api.recall(
        root.resolve(), question, project_path=project, limit=limit, mode=mode
    )
    if format == "markdown":
        typer.echo(render_recall_packet(result["packet"]).rstrip())
        return
    echo_json(result)


@hub_app.command("reflect")
def reflect_cmd(
    project_id: str = typer.Argument(...),
    root: Path = wiki_arg(),
) -> None:
    """Reflect processed evidence into one project STATE.md."""

    from flowmory import memory_api as flowmory_memory_api

    typer.echo(flowmory_memory_api.reflect_project(root.resolve(), project_id))


@hub_app.command("rebuild-projects")
def rebuild_projects_cmd(
    root: Path = wiki_arg(),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report page writes/removals without modifying derived pages.",
    ),
) -> None:
    """Rebuild derived project memory from admitted processed evidence."""

    from flowmory import project_memory as flowmory_project_memory

    report = flowmory_project_memory.rebuild_project_pages(root.resolve(), dry_run=dry_run)
    echo_json(report.as_dict())


@hub_app.command("register-project")
def register_project_cmd(
    project: Path = typer.Argument(...),
    root: Path = wiki_arg(),
) -> None:
    """Register one canonical project for shared memory and CBMEM."""

    from flowmory import registry as flowmory_registry

    echo_json(flowmory_registry.register(root.resolve(), project))


@hub_app.command("recover-privacy")
def recover_privacy_cmd(
    root: Path = typer.Option(Path("."), "--root"),
    apply: bool = typer.Option(False, "--apply", help="Requeue safe originals; otherwise report only."),
) -> None:
    """Revalidate old privacy quarantine without bypassing current protection."""
    from flowmory import ingest as flowmory_ingest

    typer.echo(json.dumps(flowmory_ingest.recover_false_privacy_rejections(root.resolve(), apply=apply)))


@hub_app.command("run-supervisor")
def run_supervisor_cmd(
    root: Path = wiki_arg(),
    force: bool = typer.Option(False, "--force", help="Run a full cycle now, regardless of the six-hour due check."),
) -> None:
    """Run the supervisor; execute the full cycle when the six-hour window is due."""

    from flowmory.harvest import mutable_ownership_issues

    resolved = root.resolve()
    issues = mutable_ownership_issues(resolved)
    if issues:
        typer.secho(
            "refusing supervisor write: mutable data is owned outside the selected root",
            err=True,
            fg=typer.colors.RED,
        )
        for issue in issues:
            typer.secho(f"- {issue}", err=True)
        raise typer.Exit(2)

    from flowmory.supervisor import run_supervisor

    raise typer.Exit(run_supervisor(resolved, force=force))


@hub_app.command("migrate-data-owner")
def migrate_data_owner_cmd(
    manifest: Path = typer.Option(..., "--manifest", help="Reviewed read-only migration manifest."),
    approval_id: str = typer.Option(..., "--approval-id", help="Manifest-bound approval id."),
    root: Path = typer.Option(Path("."), "--root", help="Flowmory checkout root."),
    runtime_base: Path | None = typer.Option(
        None,
        "--runtime-base",
        help="Expected runtime base; defaults to the selected HOME layout.",
    ),
    home: Path | None = typer.Option(None, "--home", help="Override HOME for local verification."),
    json_output: bool = typer.Option(False, "--json", help="Emit the migration report as JSON."),
) -> None:
    """Apply only a verified, manifest-bound local data-owner migration."""

    from flowmory import migration as flowmory_migration
    from flowmory.harvest import runtime_paths

    resolved_root = root.expanduser().resolve()
    selected_runtime_base = (
        runtime_base.expanduser().resolve()
        if runtime_base is not None
        else runtime_paths(resolved_root, home=home).runtime_base.resolve()
    )
    try:
        report = flowmory_migration.apply_data_owner_migration(
            manifest.expanduser(),
            approval_id,
            root=resolved_root,
            runtime_base=selected_runtime_base,
            home=home.expanduser().resolve() if home else None,
        )
    except (flowmory_migration.MigrationApprovalError, OSError, RuntimeError) as exc:
        raise usage_error(f'migration refused: {exc}') from exc
    if json_output:
        echo_json(report)
    else:
        typer.secho("local data-owner migration applied", fg=typer.colors.GREEN)
        typer.echo(f"runtime_root: {report['runtime_root']}")
        typer.echo(f"manifest: {report['manifest_path']}")
        typer.echo(f"approval_id: {report['approval_id']}")


@hub_app.command("install-shell-hook")
def install_shell_hook_cmd(
    ctx: typer.Context,
    root: Path = wiki_arg(),
    rc: Path | None = typer.Option(None, '--rc', help='Override rcfile path (default: ~/.zshrc).'),
    dry_run: bool = typer.Option(False, '--dry-run', help='Show what would be touched.'),
) -> None:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


@hub_app.command("install-ide-companion")
def install_ide_companion_cmd(
    tool: str = typer.Option("vscode", "--tool", help="vscode | cursor | trae | kiro."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Resolve the host without installing."),
) -> None:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


@hub_app.command("uninstall-shell-hook")
def uninstall_shell_hook_cmd(
    rc: Path | None = typer.Option(None, '--rc', help='Override rcfile path (default: ~/.zshrc).'),
) -> None:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


@hub_app.command("fixup-project-pages")
def fixup_project_pages_cmd(
    root: Path = wiki_arg(),
) -> None:
    """Rewrite project pages to use the canonical inline-YAML frontmatter.

    Used after a schema migration so the audit stops reporting empty
    ``tags`` lists. No data is dropped — only the header is re-emitted.
    """

    from flowmory import project_memory as flowmory_project_memory

    rewritten = flowmory_project_memory.normalize_existing_pages(root.resolve())
    for path in rewritten:
        typer.echo(f"rewrote {path.name}")
    typer.echo(f"({len(rewritten)} project page(s) updated)")


@hub_app.command("forget")
def forget_cmd(
    event_id: str = typer.Argument(..., help="event_id (uuid) to remove from memory"),
    root: Path = wiki_arg(),
) -> None:
    """Remove a single event from raw/, event-index, and its project page."""

    from flowmory import forget as flowmory_forget

    result = flowmory_forget.forget_event(root.resolve(), event_id)
    if not result.deleted_files and not result.index_updated:
        typer.secho(
            f"(no record of {event_id}; nothing to do)", fg=typer.colors.YELLOW
        )
        raise typer.Exit(0)
    for path in result.deleted_files:
        typer.echo(f"deleted {path}")
    if result.page_updated and result.page_path is not None:
        typer.echo(f"updated {result.page_path}")


@hub_app.command("retention")
def retention_cmd(
    days: int = typer.Option(30, "--days", help="Delete events older than N days."),
    bucket: str = typer.Option('processed', '--bucket', help='inbox|processed|rejected|failed'),
    root: Path = wiki_arg(),
) -> None:
    """Drop event JSON files older than --days from one bucket."""

    from flowmory import forget as flowmory_forget

    if bucket == "inbox":
        raise usage_error('refusing to apply retention against inbox (pending events are sacred)')
    removed = flowmory_forget.apply_retention(
        root.resolve(), bucket=bucket, older_than_days=days
    )
    for path in removed:
        typer.echo(f"pruned {path}")
    typer.echo(f"({len(removed)} file(s) removed)")


@hub_app.command("install-ide-hooks")
def install_ide_hooks_cmd(
    root: Path = wiki_arg(),
    home: Path | None = typer.Option(
        None,
        "--home",
        help="Override $HOME (used by tests). Defaults to Path.home().",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would be touched without writing.",
    ),
    tools: str = typer.Option(
        "claude-code,codex,cursor,kiro,opencode,trae,minimax,gemini-cli,antigravity",
        "--tools",
        help="Comma-separated list of IDE tools to install hooks for.",
    ),
) -> None:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


@hub_app.command("handoff-create")
def handoff_create_cmd(
    project_id: str = _project_id_option(),
    task_id: str = typer.Option(..., "--task-id", "-t"),
    objective: str = typer.Option("", "--objective", "-o"),
    current_state: str = typer.Option("", "--current-state", "-s"),
    source_tool: str = typer.Option("claude-code", "--source-tool"),
    supersedes: str | None = typer.Option(None, "--supersedes"),
    next_action: str = typer.Option("", "--next-action"),
    root: Path = typer.Argument(Path(".")),
) -> None:
    """Create a handoff packet for ``project_id`` (spec §4 / §11)."""

    from flowmory.handoff import create_handoff

    packet = create_handoff(
        root.resolve(),
        project_id=project_id,
        task_id=task_id,
        objective=objective,
        current_state=current_state,
        source_tool=source_tool,
        supersedes=supersedes,
        next_action=next_action,
    )
    typer.echo(packet.handoff_id)


@hub_app.command("handoff-current")
def handoff_current_cmd(
    project_id: str = _project_id_option(),
    root: Path = typer.Argument(Path(".")),
) -> None:
    """Print the active handoff (or nothing) for ``project_id``."""

    from flowmory.handoff import load_active, render_handoff_markdown

    packet = load_active(root.resolve(), project_id=project_id)
    if packet is None:
        raise typer.Exit(1)
    typer.echo(render_handoff_markdown(packet))


@hub_app.command("handoff-ack")
def handoff_ack_cmd(
    handoff_id: str = _handoff_id_option(),
    target_tool: str = typer.Option(..., "--target-tool"),
    root: Path = typer.Argument(Path(".")),
) -> None:
    """Record that ``target_tool`` read this handoff."""

    from flowmory.handoff import ack_handoff

    ack_handoff(root.resolve(), handoff_id=handoff_id, target_tool=target_tool)
    typer.echo("ack recorded")


@hub_app.command("handoff-close")
def handoff_close_cmd(
    handoff_id: str = _handoff_id_option(),
    root: Path = typer.Argument(Path(".")),
) -> None:
    """Close a handoff: stamp ``closed_at`` and clear the active pointer."""

    from flowmory.handoff import close_handoff

    closed = close_handoff(root.resolve(), handoff_id=handoff_id)
    typer.echo(closed.closed_at)


def register(app: typer.Typer) -> None:
    """Mount the hub subcommand tree onto the main Typer app."""

    app.add_typer(hub_app, name="hub")


__all__ = ["hub_app", "register"]
