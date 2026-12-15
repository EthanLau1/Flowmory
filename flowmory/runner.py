"""Legacy stage helpers and compatibility entry for passive collection."""

from __future__ import annotations

import json
import hashlib
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowmory import lifecycle
from flowmory.audit import AuditReport
from flowmory.context import build as build_context
from flowmory.export import write_ai_exports
from flowmory.adapters import write_global_adapters
from flowmory.cbmem_bridge import sync_registered_projects
from flowmory.cycle_receipt import (
    SourceResult,
    StageResult,
)
from flowmory.ingest import run as ingest_run
from flowmory.insights import load_processed_events
from flowmory.memory_compiler import analyze_pending as analyze_pending  # legacy import compatibility
from flowmory.project_memory import rebuild_project_pages
from flowmory.structured_candidates import generate_candidates as generate_candidates  # compatibility
from flowmory.structured_candidates import seed_analysis_candidates as seed_analysis_candidates  # legacy import compatibility
from flowmory.tool_registry import ToolRegistry, default_registry
from flowmory.registry import load as load_projects
from flowmory.watch import render_watch_report, run_watch
from flowmory.runtime_lock import subprocess_options


@dataclass(frozen=True)
class CycleRunReport:
    """The bounded cycle result before the immutable receipt is committed."""

    code: int
    sources: tuple[SourceResult, ...]
    stages: tuple[StageResult, ...]
    degraded_sources: tuple[str, ...] = ()
    quality_warning: bool = False
    context_ok: bool = True
    raw_writable: bool = True
    recall_ok: bool = True
    errors: tuple[str, ...] = ()
    counts: dict[str, int] | None = None
    audit_report: AuditReport | None = None
    context_output: str = ""
    analysis_report: dict[str, Any] | None = None


def _adapter_modules_from_registry(
    registry: ToolRegistry | None = None, *, observers: bool = False,
) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """Preserve registry order and keep observers separate from capture proof."""
    if registry is None:
        registry = default_registry()
    return tuple(
        (definition.tool_id, module, ())
        for definition in registry.enabled()
        for module in (definition.observer_modules if observers else definition.collector_modules)
    )


def _adapter_modules_for(root: Path) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    return _adapter_modules_from_registry(ToolRegistry.load(root))


def _observer_modules_for(root: Path) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    return _adapter_modules_from_registry(ToolRegistry.load(root), observers=True)


ADAPTER_MODULES = _adapter_modules_from_registry()


def _run_adapter(name: str, module: str, root: Path, extra: tuple[str, ...]) -> tuple[int, str]:
    project_paths: tuple[str | None, ...]
    if module in {
        "adapters.hooks.vscode_tasks",
        "adapters.hooks.cursor_tasks",
    }:
        # These collectors read a project-owned .flowmory/events.jsonl.
        # Running them without a registered project used to produce a parser
        # error and made a missing project look like a broken adapter.
        projects = load_projects(root)
        project_paths = tuple(
            str(row.get("canonical_path"))
            for row in projects.values()
            if isinstance(row, dict) and str(row.get("canonical_path") or "").strip()
        )
        if not project_paths:
            return 0, f"adapter {name}: no registered projects"
    else:
        project_paths = (None,)

    statuses: list[int] = []
    details: list[str] = []
    for project_path in project_paths:
        args = [sys.executable, "-I", "-m", module, "--root", str(root)]
        if extra:
            args.extend([extra[0], str(root)])
        if project_path is not None:
            args.extend(["--project", project_path])
        try:
            result = subprocess.run(
                args, capture_output=True, text=True, timeout=60, **subprocess_options(root)
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, f"adapter {name}: {exc}"
        statuses.append(result.returncode)
        detail = (result.stderr or result.stdout or "").strip().replace("\n", " ")
        if detail:
            details.append(detail[:180])
    return (max(statuses) if statuses else 0), f"adapter {name}: {('; '.join(details))[:240] or 'ok'}"


def _sweep_shell_events(root: Path) -> int:
    shell_dir = root / "raw" / "shell"
    if not shell_dir.is_dir():
        return 0
    seen_path = root / "state" / "shell-session-events.json"
    try:
        payload = json.loads(seen_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = []
    seen = set(payload) if isinstance(payload, list) else set()
    rc = 0
    for jsonl in sorted(shell_dir.glob("*.jsonl")):
        for line_number, line in enumerate(
            jsonl.read_text(encoding="utf-8", errors="replace").splitlines(),
            start=1,
        ):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                # Older shell hooks wrote plain-text history into this folder,
                # and an active hook can also leave a temporarily partial line.
                # Preserve that source evidence, but do not fail the whole cycle.
                continue
            try:
                # Keep compatibility with the old key format while using a
                # line-content key that cannot collapse repeated commands.
                legacy_key = ":".join(
                    str(value)
                    for value in (
                        jsonl.name,
                        payload.get("ts"),
                        payload.get("session"),
                        payload.get("command"),
                    )
                )
                event_key = f"{jsonl.name}:{line_number}:{hashlib.sha256(line.encode('utf-8')).hexdigest()}"
                if event_key in seen or legacy_key in seen:
                    continue
                project_path = str(payload.get("pwd") or root)
                session_id = str(payload.get("session") or jsonl.stem)
                tool = _shell_tool_for_command(
                    str(payload.get("command") or ""), root=root
                )
                lifecycle.start(
                    root,
                    tool=tool,
                    project_path=project_path,
                    session_id=session_id,
                    source="watcher-observed",
                )
                event = {
                    "tool": tool,
                    "project_path": project_path,
                    "session_id": session_id,
                    "event_type": "workflow_observation",
                    "task": payload.get("task") or payload.get("command", ""),
                    "importance": "project",
                    "privacy": "sanitized",
                    "source": {"kind": "shell-sweep", "path": jsonl.name},
                    "tags": ["shell"],
                }
                result = subprocess.run(
                    [sys.executable, "-I", "-m", "flowmory.cli", "hub", "record", json.dumps(event), "--root", str(root)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    **subprocess_options(root),
                )
                rc |= result.returncode
                if result.returncode == 0:
                    lifecycle.stop(
                        root,
                        tool=tool,
                        project_path=project_path,
                        session_id=session_id,
                        task="Shell command observed complete",
                        source="watcher-observed",
                    )
                    seen.add(event_key)
            except (OSError, subprocess.TimeoutExpired):
                rc |= 1
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    seen_path.write_text(json.dumps(sorted(seen)), encoding="utf-8")
    return rc


def _shell_tool_for_command(command: str, *, root: Path | None = None) -> str:
    """Infer a registered CLI identity without retaining the full command.

    Alias resolution must come from the versioned registry, otherwise a new
    registered CLI can still be written as generic ``shell`` evidence.
    """

    registry = ToolRegistry.load(root) if root is not None else default_registry()
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    for token in tokens[:6]:
        name = Path(token).name.lower()
        definition = registry.resolve(name)
        if definition and set(definition.surfaces).intersection({"cli", "shell"}):
            return definition.tool_id
    return "shell"


def _run_cycle_stages(root: Path) -> CycleRunReport:
    root = root.resolve()
    sources: list[SourceResult] = []
    stages: list[StageResult] = []
    degraded: list[str] = []
    errors: list[str] = []
    code = 0
    # This intake is independent of every host collector/hook below. A host's
    # unavailable callback cannot prevent file-based workflow/memory/skills fusion.
    try:
        from flowmory.collection import collect
        result = collect(root)
        stages.append(StageResult(name="independent-collection", status=result['status'],
                                  detail=json.dumps(result)))
    except Exception as exc:
        degraded.append("independent-collection")
        errors.append(f"independent-collection: {exc}")
        stages.append(StageResult(name="independent-collection", status="degraded", error=str(exc)))
    registry = ToolRegistry.load(root)
    for kind, modules in (
        ("collector", _adapter_modules_for(root)),
        ("observer", _observer_modules_for(root)),
    ):
        for name, module, extra in modules:
            adapter_rc, detail = _run_adapter(name, module, root, extra)
            print(detail)
            source_name = f"{name}:observer" if kind == "observer" else name
            if any(s.name == source_name for s in sources):
                source_name = f"{source_name}:{module}"
            if adapter_rc:
                degraded.append(name)
                errors.append(detail)
            sources.append(
                SourceResult(
                    name=source_name,
                    status="degraded" if adapter_rc else "ok",
                    detail=detail,
                    error=detail if adapter_rc else "",
                )
            )

    shell_rc = _sweep_shell_events(root)
    sources.append(
        SourceResult(
            name="shell",
            status="degraded" if shell_rc else "ok",
            detail="shell lifecycle sweep",
            error="shell sweep failed" if shell_rc else "",
        )
    )
    if shell_rc:
        degraded.append("shell")
        errors.append("shell sweep failed")

    for definition in registry.enabled():
        if (
            not definition.collector_modules
            and not definition.observer_modules
            and definition.capture_mode in {"native_hook", "shell_lifecycle"}
        ):
            sources.append(
                SourceResult(
                    name=definition.tool_id,
                    status="hook_only",
                    detail=f"captured by {definition.capture_mode}",
                )
            )

    cbmem_report = sync_registered_projects(root)
    print(f"cbmem: {cbmem_report.get('status')} projects={len(cbmem_report.get('projects', {}))}")
    cbmem_status = str(cbmem_report.get("status") or "unknown")
    if cbmem_report.get("projects") and cbmem_status in {"failed", "unavailable", "degraded"}:
        degraded.append("cbmem")
        errors.append(f"cbmem: {cbmem_status}")
    stages.append(StageResult(name="cbmem", status="degraded" if cbmem_status in {"failed", "unavailable", "degraded"} else "ok", detail=cbmem_status))

    ingest = ingest_run(root, with_lock=True)
    print(ingest.render())
    ingest_failed = bool(ingest.failed)
    if ingest.failed:
        code = max(code, 3)
        errors.append("ingest failed")
    stages.append(StageResult(name="ingest", status="failed" if ingest_failed else "ok", detail=ingest.render()))

    try:
        rebuild = rebuild_project_pages(root)
        stages.append(
            StageResult(
                name="project-rebuild",
                status="ok",
                detail=f"written={rebuild.pages_written} removed={rebuild.pages_removed}",
            )
        )
    except Exception as exc:  # noqa: BLE001
        degraded.append("project-rebuild")
        errors.append(f"project-rebuild: {exc}")
        stages.append(StageResult(name="project-rebuild", status="degraded", error=str(exc)))

    try:
        # Revoking derived approvals is deterministic source lifecycle work,
        # independent of the retired model-analysis scheduler.
        from flowmory.stable_promotion import revalidate_promotions

        revalidate_promotions(root)
        processed_events = load_processed_events(root)
        stages.append(
            StageResult(
                name="deterministic-organization",
                status="ok",
                detail=f"source_events={len(processed_events)}; model_queue_created=0",
            )
        )
    except Exception as exc:  # noqa: BLE001
        degraded.append("candidate-synthesis")
        errors.append(f"candidate-synthesis: {exc}")
        stages.append(StageResult(name="candidate-synthesis", status="degraded", error=str(exc)))

    # Rule organization never creates or schedules model-analysis work.
    # Historical candidates remain available through the compatibility readers.
    analysis_report: dict[str, Any] = {
        "status": "disabled_by_policy", "analyzed": [], "deferred": [],
        "dead_letter": [], "errors": [],
    }
    stages.append(StageResult(name="optional-analysis", status="disabled_by_policy",
                              detail="model dispatch disabled; rule organization active"))

    watch = run_watch(root, eval_suite=None, eval_mode="standard")
    print(render_watch_report(watch))
    federation = getattr(watch, "federation", None) or {}
    if federation.get("status") == "error":
        degraded.append("memory-federation")
        errors.append(f"memory-federation: {federation.get('error', 'unknown error')}")
    stages.append(
        StageResult(
            name="memory-federation",
            status="degraded" if federation.get("status") == "error" else "ok",
            detail=(
                f"release={federation.get('release_id', 'none')} "
                f"active={federation.get('active', 0)} "
                f"conflicted={federation.get('conflicted', 0)}"
            ),
            error=str(federation.get("error", "")),
        )
    )
    context_ok = True
    context_output = ""
    try:
        context_smoke = build_context(root, tool="supervisor", project_path=None, format="json")
        context_ok = context_smoke.ok
        context_output = context_smoke.markdown
        if not context_ok:
            degraded.append("context")
            errors.append("context smoke returned empty output")
        stages.append(StageResult(name="context-smoke", status="ok" if context_ok else "degraded"))
    except Exception as exc:  # noqa: BLE001
        context_ok = False
        degraded.append("context")
        errors.append(f"context: {exc}")
        stages.append(StageResult(name="context-smoke", status="degraded", error=str(exc)))

    quality_warning = not bool(watch.audit.ok) or not context_ok
    if quality_warning:
        degraded.append("audit")
        errors.append("audit/eval quality checks did not pass")
    stages.append(StageResult(name="audit", status="degraded" if quality_warning else "ok", detail="watch completed"))

    try:
        export_report = write_ai_exports(root)
        stages.append(StageResult(name="exports", status="ok", detail=f"pages={export_report.pages}"))
    except Exception as exc:  # noqa: BLE001
        degraded.append("exports")
        errors.append(f"exports: {exc}")
        stages.append(StageResult(name="exports", status="degraded", error=str(exc)))

    try:
        write_global_adapters(root)
        stages.append(StageResult(name="adapter-render", status="ok"))
    except Exception as exc:  # noqa: BLE001
        degraded.append("adapter-render")
        errors.append(f"adapter-render: {exc}")
        stages.append(StageResult(name="adapter-render", status="degraded", error=str(exc)))

    raw_events = root / "raw" / "events" / "inbox"
    raw_writable = True
    try:
        raw_events.mkdir(parents=True, exist_ok=True)
        raw_writable = raw_events.is_dir()
    except OSError:
        raw_writable = False
    if not raw_writable:
        code = max(code, 1)
        errors.append("raw evidence inbox is not writable")

    processed_count = _ingest_count(ingest, "processed_count", "processed")
    rejected_count = _ingest_count(ingest, "rejected_count", "rejected")
    failed_count = _ingest_count(ingest, "failed_count", "failed")
    counts = {
        "processed": processed_count,
        "accepted": processed_count,
        "rejected": rejected_count,
        "failed": failed_count,
    }
    audit_report = watch.audit if isinstance(watch.audit, AuditReport) else None
    return CycleRunReport(
        code=code,
        sources=tuple(sources),
        stages=tuple(stages),
        degraded_sources=tuple(dict.fromkeys(degraded)),
        quality_warning=quality_warning,
        context_ok=context_ok,
        raw_writable=raw_writable,
        recall_ok=not ingest_failed,
        errors=tuple(errors),
        counts=counts,
        audit_report=audit_report,
        context_output=context_output,
        analysis_report=analysis_report,
    )


def _ingest_count(report: Any, count_attr: str, collection_attr: str) -> int:
    """Read an ingest count without confusing tuples or legacy test doubles."""

    value = getattr(report, count_attr, None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    collection = getattr(report, collection_attr, ())
    if isinstance(collection, (tuple, list, set, dict)):
        return len(collection)
    return int(collection) if isinstance(collection, bool) else 0


def _archive_health_snapshot(root: Path, cycle_id: str, health_path: Path) -> Path:
    target = root / "state" / "receipts" / "health" / f"{cycle_id}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as handle:
        handle.write(health_path.read_bytes())
    return target


def run_cycle(root: Path) -> int:
    """Retired full-cycle entry delegates safely to passive bounded refresh."""
    from flowmory.collection import run_refresh

    return run_refresh(root)


# The old private entry must also use the guarded passive refresh.
_run_cycle_unlocked = run_cycle
