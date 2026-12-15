"""Source auto-watch helpers for the wiki workflow."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from flowmory.audit import AuditReport, render_audit_report


@dataclass(frozen=True)
class WatchState:
    generated_at: str
    sources: dict[str, str]


@dataclass(frozen=True)
class WatchReport:
    root: Path
    changed_sources: tuple[str, ...]
    harvested: bool
    audit: AuditReport
    state_path: Path
    federation: dict[str, object] | None = None
    refresh: dict[str, object] | None = None

    @property
    def changed(self) -> bool:
        return bool(self.changed_sources)


def run_watch(root: Path, *, eval_suite: Path | None = None, eval_mode: str = "standard") -> WatchReport:
    """Compatibility wake: bounded passive refresh, no audit or host maintenance."""
    from flowmory.collection import refresh
    root = root.resolve()
    result = refresh(root)
    pending = (result.get('status') not in {'ok', 'degraded'}
               or result.get('publication', {}).get('status') in {'error', 'blocked', 'pending'})
    # Compatibility report has no automatic audit run; zero checks ran.
    audit = AuditReport(root, int(pending), 0, 0, 0, 0)
    return WatchReport(root=root, changed_sources=() if result.get('unchanged') else ('collection',),
                       harvested=not pending and not result.get('unchanged', False), audit=audit,
                       state_path=root / 'state/.native-refresh/refresh.json',
                       federation=result.get('publication'), refresh=result)


def render_watch_report(report: WatchReport) -> str:
    lines = [
        f"# Watch Report — {report.root.name}",
        "",
        f"- Changed sources: {len(report.changed_sources)}",
        f"- Harvested: {'yes' if report.harvested else 'no'}",
        f"- State file: {report.state_path}",
        "",
    ]
    if report.changed_sources:
        lines.append("## Changed Sources")
        for item in report.changed_sources:
            lines.append(f"- {item}")
        lines.append("")
    if report.refresh is not None:
        lines.extend(["- Audit: not run by passive refresh", f"- Refresh: {report.refresh.get('status')}",
                      f"- Coverage: {report.refresh.get('coverage', {})}"])
    else:
        lines.append(render_audit_report(report.audit))
    return "\n".join(lines)
