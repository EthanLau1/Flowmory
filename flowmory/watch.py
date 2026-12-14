"""Source auto-watch helpers for the wiki workflow."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from flowmory.audit import AuditReport, render_audit_report
from flowmory.harvest import configured_source_groups
_MAX_FINGERPRINT_FILES = 5000
_MAX_FINGERPRINT_BYTES = 50 * 1024 * 1024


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


def _state_path(root: Path) -> Path:
    return root / "automation" / "watch-state.json"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_fingerprint(path: Path) -> str:
    """Inspection helper uses the same bounded complete signature primitive."""
    from flowmory.source_capture import _source_signature
    try:
        return _source_signature({'path': str(path), 'category': 'memory'})
    except (OSError, ValueError):
        return 'unavailable'


def _collect_current_state(root: Path) -> dict[str, str]:
    fingerprints: dict[str, str] = {}
    for group in configured_source_groups(root):
        for source in group.sources:
            key = f"{group.key}|{source.label}|{source.path}"
            fingerprints[key] = _file_fingerprint(source.path)
    capture_path = root / "state/native-capture.json"
    if capture_path.exists():
        fingerprints["state|native-capture"] = _file_fingerprint(capture_path)
    events_dir = root / "raw/events/processed"
    if events_dir.exists():
        fingerprints["raw|events-processed"] = _file_fingerprint(events_dir)
    return fingerprints


def _load_state(path: Path) -> WatchState | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    sources = payload.get("sources")
    if not isinstance(sources, dict):
        return None
    return WatchState(
        generated_at=str(payload.get("generated_at", "")),
        sources={str(k): str(v) for k, v in sources.items()},
    )


def _save_state(path: Path, current: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": date.today().isoformat(),
        "sources": current,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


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
