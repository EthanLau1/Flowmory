"""Read an existing project graph through the optional codebase-memory CLI.

Use ``flowmory cbmem doctor`` to check tool availability and
``flowmory cbmem index-status <project-dir>`` to inspect an index.
The legacy indexing entry remains disabled.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Default binary lookup order: explicit env, then PATH. We accept either the
# long upstream name `codebase-memory-mcp` or the friendly `cbmem` symlink.
_DEFAULT_BINARIES = ("codebase-memory-mcp", "cbmem", "codebase-memory")


def source_config(root: Path) -> dict:
    from flowmory.state_io import read_optional_object

    path = root / "flowmory-sources.json"
    payload = read_optional_object(path, strict_text=True) if path.is_file() else None
    config = (payload or {}).get("cbmem")
    return config if isinstance(config, dict) else {}


def configured_projects(config: dict) -> list[str]:
    projects = config.get("projects")
    if not isinstance(projects, list):
        return []
    return [p for p in projects if isinstance(p, str) and p.strip()]


@dataclass(frozen=True)
class CbmemResult:
    """Result of a ``codebase-memory-mcp cli <tool>`` invocation."""

    ok: bool
    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    def json(self) -> Any:
        """Parse stdout as JSON, or raise ValueError if not JSON."""
        if not self.stdout.strip():
            raise ValueError("cbmem returned empty stdout; cannot parse as JSON")
        return json.loads(self.stdout)


class CbmemNotFoundError(RuntimeError):
    """Raised when no ``codebase-memory-mcp`` binary is found on PATH."""


def resolve_binary() -> str:
    """Find the codebase-memory binary.

    Lookup order:
      1. ``LBM_CBMEM_BIN`` env var (explicit override).
      2. ``$LBM_BIN_DIR`` if set — only ``codebase-memory-mcp``.
      3. ``~/bin/`` — accept any of the default names.
      4. PATH — ``shutil.which`` for each candidate.

    Raises :class:`CbmemNotFoundError` if no binary is found.
    """
    override = os.environ.get("LBM_CBMEM_BIN")
    if override:
        if Path(override).is_file():
            return str(Path(override).resolve())
        raise CbmemNotFoundError(
            f"LBM_CBMEM_BIN points at {override!r} but no file exists there"
        )

    custom_dir = os.environ.get("LBM_BIN_DIR")
    if custom_dir:
        candidate = Path(custom_dir) / "codebase-memory-mcp"
        if candidate.is_file():
            return str(candidate.resolve())

    home_bin = Path.home() / "bin"
    for name in _DEFAULT_BINARIES:
        candidate = home_bin / name
        if candidate.is_file():
            return str(candidate.resolve())

    for name in _DEFAULT_BINARIES:
        found = shutil.which(name)
        if found:
            return found

    raise CbmemNotFoundError(
        "Could not find `codebase-memory-mcp` on PATH. "
        "Install it (see module docstring) or set LBM_CBMEM_BIN."
    )


def _run(
    binary: str,
    tool: str,
    args: dict[str, Any] | None,
    *,
    cwd: Path | None = None,
    timeout: float = 60.0,
    as_json: bool = True,
) -> CbmemResult:
    """Invoke ``codebase-memory-mcp cli [--json] <tool> [json_args]``.

    ``args`` is JSON-encoded and passed as a single argv item. ``as_json``
    toggles the ``--json`` flag on the binary, which makes it emit structured
    JSON instead of pretty text.
    """
    if tool not in {"index_status", "search_graph", "get_architecture", "trace_path", "detect_changes", "dead_code"} or (args and args.get("persistence")):
        raise PermissionError("E_HOST_WRITE_RETIRED")
    payload = json.dumps(args or {}, ensure_ascii=False)
    cmd: tuple[str, ...] = (binary, "cli")
    if as_json:
        cmd = (*cmd, "--json")
    cmd = (*cmd, tool, payload)

    return _run_command(cmd, timeout=timeout, cwd=cwd)


def _run_command(cmd: tuple[str, ...], *, timeout: float, cwd: Path | None = None) -> CbmemResult:
    try:
        proc = subprocess.run(  # noqa: S603 — controlled binary, controlled args
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CbmemNotFoundError(f"Binary {cmd[0]!r} disappeared mid-run") from exc
    except subprocess.TimeoutExpired as exc:
        def _as_str(value: object) -> str:
            if value is None:
                return ""
            if isinstance(value, bytes):
                return value.decode("utf-8", errors="replace")
            return str(value)

        return CbmemResult(
            ok=False,
            command=cmd,
            returncode=124,
            stdout=_as_str(exc.stdout),
            stderr=_as_str(exc.stderr) + f"\n[cbmem] timeout after {timeout}s",
        )

    return CbmemResult(
        ok=proc.returncode == 0,
        command=cmd,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def doctor(*, timeout: float = 15.0) -> CbmemResult:
    """Check binary health without requiring an indexed project."""
    binary = resolve_binary()
    cmd = (binary, "--version")
    return _run_command(cmd, timeout=timeout)


def index_project(
    project_dir: Path,
    *,
    force: bool = False,
    timeout: float = 900.0,
) -> CbmemResult:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def index_status(project_dir: Path, *, timeout: float = 15.0) -> CbmemResult:
    """Return the current indexing status of ``project_dir``."""
    binary = resolve_binary()
    project = project_dir.resolve()
    return _run(
        binary, "index_status", {"project": str(project)}, cwd=project, timeout=timeout
    )


def search(
    project_dir: Path,
    query: str,
    *,
    limit: int = 20,
    timeout: float = 30.0,
) -> CbmemResult:
    """Symbol/text search across the indexed graph."""
    if not query or not query.strip():
        raise ValueError("query must be a non-empty string")
    binary = resolve_binary()
    project = project_dir.resolve()
    return _run(
        binary,
        "search_graph",
        {"project": str(project), "query": query, "limit": limit},
        cwd=project,
        timeout=timeout,
    )


def architecture(project_dir: Path, *, timeout: float = 30.0) -> CbmemResult:
    """Architecture summary: languages, packages, entry points, routes."""
    binary = resolve_binary()
    project = project_dir.resolve()
    return _run(
        binary,
        "get_architecture",
        {"project": str(project)},
        cwd=project,
        timeout=timeout,
    )


def trace_path(
    project_dir: Path,
    symbol: str,
    *,
    depth: int = 3,
    timeout: float = 30.0,
) -> CbmemResult:
    """Follow call-graph edges out from ``symbol``."""
    binary = resolve_binary()
    project = project_dir.resolve()
    return _run(
        binary,
        "trace_path",
        {"project": str(project), "symbol": symbol, "depth": depth},
        cwd=project,
        timeout=timeout,
    )


def detect_changes(
    project_dir: Path,
    *,
    base: str = "HEAD",
    timeout: float = 60.0,
) -> CbmemResult:
    """Map a git diff to affected symbols."""
    binary = resolve_binary()
    project = project_dir.resolve()
    return _run(
        binary,
        "detect_changes",
        {"project": str(project), "base": base},
        cwd=project,
        timeout=timeout,
    )


def dead_code(project_dir: Path, *, timeout: float = 60.0) -> CbmemResult:
    """List symbols with no incoming callers."""
    binary = resolve_binary()
    project = project_dir.resolve()
    return _run(
        binary, "dead_code", {"project": str(project)}, cwd=project, timeout=timeout
    )


def semantic_search(
    project_dir: Path,
    query: str,
    *,
    limit: int = 10,
    timeout: float = 30.0,
) -> CbmemResult:
    """Vector search over indexed symbols."""
    binary = resolve_binary()
    project = project_dir.resolve()
    return _run(
        binary,
        "search_graph",
        {"project": str(project), "semantic_query": query.split(), "limit": limit},
        cwd=project,
        timeout=timeout,
    )


def graph_db_path(project_dir: Path) -> Path:
    """Return the on-disk location of the project's code graph artifact."""
    return (project_dir.resolve() / ".codebase-memory" / "graph.db.zst")


def is_indexed(project_dir: Path) -> bool:
    """True iff ``project_dir`` already has a code graph on disk."""
    return graph_db_path(project_dir).is_file()


# --- Pretty printers used by the CLI layer -----------------------------------


def _failure(command: str, result: CbmemResult) -> str:
    return f"[cbmem {command}] FAIL (exit {result.returncode})\n{result.stderr.strip()}"


def render_doctor_report(result: CbmemResult) -> str:
    if not result.ok:
        return _failure("doctor", result)
    return f"[cbmem doctor] OK\n{result.stdout.strip() or 'binary responded'}"


def render_index_report(project_dir: Path, result: CbmemResult) -> str:
    if not result.ok:
        return (
            f"[cbmem index] FAIL on {project_dir} (exit {result.returncode})\n"
            f"{result.stderr.strip()}"
        )
    artifact = graph_db_path(project_dir)
    lines = [f"[cbmem index] indexed {project_dir}"]
    if artifact.is_file():
        size_mb = artifact.stat().st_size / (1024 * 1024)
        lines.append(f"  artifact: {artifact} ({size_mb:.1f} MB)")
    if result.stdout.strip():
        lines.append(f"  output: {result.stdout.strip()[:200]}")
    return "\n".join(lines)


def render_search_report(query: str, result: CbmemResult) -> str:
    if not result.ok:
        return (
            f"[cbmem search] FAIL for {query!r} (exit {result.returncode})\n"
            f"{result.stderr.strip()}"
        )
    if not result.stdout.strip():
        return f"[cbmem search] no matches for {query!r}"
    return f"[cbmem search] {query!r}:\n{result.stdout.rstrip()[:500]}"


def render_architecture_report(result: CbmemResult) -> str:
    if not result.ok:
        return _failure("architecture", result)
    return result.stdout.rstrip()[:2000] or "(no output)"


def render_trace_report(symbol: str, result: CbmemResult) -> str:
    if not result.ok:
        return (
            f"[cbmem trace] FAIL for {symbol!r} (exit {result.returncode})\n"
            f"{result.stderr.strip()}"
        )
    return result.stdout.rstrip()[:1000] or f"(no callers/callees for {symbol!r})"


def render_changes_report(result: CbmemResult) -> str:
    if not result.ok:
        return _failure("detect-changes", result)
    return result.stdout.rstrip() or "(no changes detected)"


def render_dead_code_report(result: CbmemResult) -> str:
    if not result.ok:
        return _failure("dead-code", result)
    return result.stdout.rstrip() or "(no dead code found)"


def render_query_report(result: CbmemResult) -> str:
    if not result.ok:
        return _failure("query", result)
    out = result.stdout.rstrip()
    if not out:
        return "(empty result set)"
    # Pretty-print JSON if it parses, else return raw.
    try:
        return json.dumps(json.loads(out), indent=2, ensure_ascii=False)
    except json.JSONDecodeError:
        return out


__all__ = [
    "CbmemNotFoundError",
    "CbmemResult",
    "resolve_binary",
    "doctor",
    "index_project",
    "index_status",
    "search",
    "architecture",
    "trace_path",
    "detect_changes",
    "dead_code",
    "semantic_search",
    "graph_db_path",
    "is_indexed",
    "render_doctor_report",
    "render_index_report",
    "render_search_report",
    "render_architecture_report",
    "render_trace_report",
    "render_changes_report",
    "render_dead_code_report",
    "render_query_report",
]
