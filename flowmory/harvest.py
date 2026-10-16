"""Automatic source harvesting and memory-governance snapshots."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Iterable

from flowmory.analysis import analyze_wiki, write_analysis_report
from flowmory.behavior_contract import write_snapshot as write_behavior_snapshot
from flowmory.compile import compile_raw_sources
from flowmory.dashboard import write_dashboard_html
from flowmory.export import write_ai_exports
from flowmory.privacy import redact_text
from flowmory.raw_tracker import run_raw_sync


SNAPSHOT_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        ".cache",
        "Caches",
        "cache",
    }
)
HISTORICAL_HARVEST_PAGE_MAX_BYTES = 128 * 1024
SCHEDULER_OWNER_PATH = Path("state/scheduler-owner.json")


@dataclass(frozen=True)
class SourceFileSpec:
    path: Path
    label: str
    required: bool = False


@dataclass(frozen=True)
class SourceGroupSpec:
    key: str
    title: str
    target_page: str
    tags: tuple[str, ...]
    sources: tuple[SourceFileSpec, ...]


@dataclass(frozen=True)
class HarvestOutcome:
    root: Path
    captured: tuple[tuple[str, str, str], ...]
    missing: tuple[tuple[str, str], ...]
    snapshot_page: Path
    governance_page: Path
    dashboard_page: Path
    sync_code: int
    sync_message: str
    analysis_report_path: Path
    compiled_count: int


@dataclass(frozen=True)
class ScheduleOutcome:
    root: Path
    label: str
    interval_seconds: int
    runtime_root: Path
    script_path: Path
    runner_path: Path
    launch_runner_path: Path
    plist_path: Path
    launch_agents_plist_path: Path


@dataclass(frozen=True)
class RuntimePaths:
    """The executable/data split used by the installed runtime."""

    runtime_base: Path
    app_venv: Path
    flowmory_bin: Path
    data_root: Path
    state_root: Path


@dataclass(frozen=True)
class RuntimeInstallReport:
    """A staged install report; no live runtime path is changed."""

    paths: RuntimePaths
    staging_root: Path
    staged_venv: Path
    manifest_path: Path
    source_revision: str
    package_version: str
    file_hashes: dict[str, str]
    import_probe: dict[str, object]


def _home() -> Path:
    return Path(os.environ.get("HOME", str(Path.home()))).expanduser()


def _downloads_root() -> Path:
    return _home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Downloads"


def _runtime_root(root: Path, *, home: Path | None = None) -> Path:
    # Keep all mutable data under the one canonical DATA_ROOT. The previous
    # slugged checkout path created a second data owner beside `flowmory`.
    return runtime_paths(root, home=home).data_root


def runtime_paths(root: Path, *, home: Path | None = None) -> RuntimePaths:
    """Return canonical app/data paths without creating or changing them."""

    base = home if home is not None else _home()
    runtime_base = base / "Library" / "Application Support" / "flowmory-runtime"
    data_root = runtime_base / "flowmory"
    app_venv = runtime_base / "app" / "venv"
    return RuntimePaths(
        runtime_base=runtime_base,
        app_venv=app_venv,
        flowmory_bin=app_venv / "bin" / "flowmory",
        data_root=data_root,
        state_root=data_root / "state",
    )


def canonical_data_root(root: Path) -> Path:
    """Resolve a repository access path to its single mutable data owner.

    After the approved ownership migration, repository ``state/`` is a
    symlink into the runtime data root. Installers must not preserve the
    repository path in generated commands, because that changes behavior
    contract resolution even when the symlink currently reaches the same
    bytes. Ordinary checkouts and temporary roots remain unchanged.
    """

    resolved = root.expanduser().resolve()
    state_link = resolved / "state"
    if not state_link.is_symlink():
        return resolved
    target_state = state_link.resolve()
    owner = target_state.parent
    if owner == resolved or not (owner / "raw").exists() or not (owner / "wiki").exists():
        return resolved
    return owner


def resolve_data_root(explicit: Path | None = None) -> Path:
    """Resolve data root with strict precedence:
    1. Explicit path if provided
    2. FLOWMORY_ROOT environment variable
    3. Native user data directory (~/Library/Application Support/flowmory on macOS)

    Legacy FLOWMORY_DATA_DIR is checked for compatibility; if FLOWMORY_ROOT and FLOWMORY_DATA_DIR
    are both defined and point to different paths, raises ValueError.
    """
    if explicit is not None:
        return explicit.expanduser().resolve()

    flowmory_root_env = os.environ.get("FLOWMORY_ROOT")
    flowmory_data_dir_env = os.environ.get("FLOWMORY_DATA_DIR")

    if flowmory_root_env and flowmory_data_dir_env:
        p1 = Path(flowmory_root_env).expanduser().resolve()
        p2 = Path(flowmory_data_dir_env).expanduser().resolve()
        if p1 != p2:
            raise ValueError(
                f"Conflicting environment variables: FLOWMORY_ROOT='{p1}' and legacy FLOWMORY_DATA_DIR='{p2}' point to different paths."
            )
        return p1

    if flowmory_root_env:
        return Path(flowmory_root_env).expanduser().resolve()
    if flowmory_data_dir_env:
        return Path(flowmory_data_dir_env).expanduser().resolve()

    # Native application support
    if sys.platform == "darwin":
        default_dir = Path.home() / "Library" / "Application Support" / "flowmory"
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME")
        default_dir = (Path(xdg_data) if xdg_data else Path.home() / ".local" / "share") / "flowmory"
    return default_dir.resolve()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_runtime_import(python_path: Path) -> tuple[bool, dict[str, object]]:
    """Probe an installed interpreter and reject iCloud/source imports."""

    command = [
        str(python_path),
        "-I",
        "-c",
        (
            "import json,flowmory,sys; "
            "print(json.dumps({'module': flowmory.__file__, 'path': sys.path}))"
        ),
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        payload = json.loads(completed.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return False, {"error": str(exc), "command": command}
    module = str(payload.get("module") or "")
    paths = payload.get("path")
    path_values = [str(item) for item in paths] if isinstance(paths, list) else []
    forbidden = [value for value in [module, *path_values] if "Mobile Documents" in value]
    payload["icloud_on_path"] = forbidden
    payload["independent"] = not forbidden and str(python_path.parent.parent) in module
    return bool(payload["independent"]), payload


def build_runtime_app_staging(root: Path, *, home: Path | None = None) -> RuntimeInstallReport:
    """Build and install a wheel into an isolated temporary app directory.

    This is deliberately a staging operation. It never replaces
    ``runtime_paths(root).app_venv`` and never touches launchd.
    """

    root = root.resolve()
    paths = runtime_paths(root, home=home)
    staging_parent = Path(tempfile.mkdtemp(prefix="flowmory-runtime-staging-"))
    staging_root = staging_parent / "app"
    staged_venv = staging_root / "venv"
    wheel_dir = staging_parent / "wheel"
    wheel_dir.mkdir(parents=True, exist_ok=True)

    if shutil.which("uv"):
        build_command = ["uv", "build", "--wheel", "--out-dir", str(wheel_dir)]
    else:
        build_command = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "-w",
            str(wheel_dir),
            ".",
        ]
    subprocess.run(build_command, cwd=str(root), check=True, capture_output=True, text=True)
    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise RuntimeError("wheel build produced no wheel")
    wheel = wheels[-1]
    staged_root = staging_root
    staged_root.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "venv", str(staged_venv)], check=True)
    staged_python = staged_venv / "bin" / "python"
    subprocess.run(
        [str(staged_python), "-m", "pip", "install", "--quiet", str(wheel)],
        check=True,
        capture_output=True,
        text=True,
    )
    independent, probe = verify_runtime_import(staged_python)
    if not independent:
        raise RuntimeError(f"staged runtime is not independent: {probe}")

    source_revision = "unknown"
    try:
        source_revision = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    package_version = "unknown"
    project_file = root / "pyproject.toml"
    if project_file.is_file():
        match = re.search(
            r"^version\s*=\s*['\"]([^'\"]+)['\"]",
            project_file.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if match:
            package_version = match.group(1)
    resource_path = root / "flowmory" / "resources" / "eval-suite.txt"
    file_hashes = {"wheel": _sha256_file(wheel)}
    if resource_path.is_file():
        file_hashes["flowmory/resources/eval-suite.txt"] = _sha256_file(resource_path)
    manifest = {
        "source_revision": source_revision,
        "package_version": package_version,
        "staging_root": str(staging_root),
        "wheel": str(wheel),
        "file_hashes": file_hashes,
        "import_probe": probe,
        "live_paths_unchanged": True,
    }
    manifest_path = staging_root / "runtime-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return RuntimeInstallReport(
        paths=paths,
        staging_root=staging_root,
        staged_venv=staged_venv,
        manifest_path=manifest_path,
        source_revision=source_revision,
        package_version=package_version,
        file_hashes=file_hashes,
        import_probe=probe,
    )


def plan_mutable_ownership_migration(root: Path, *, home: Path | None = None) -> dict[str, object]:
    """Describe ownership changes without touching either side of a link."""

    root = root.resolve()
    paths = runtime_paths(root, home=home)
    mutable = ("wiki", "raw", "automation", "state", "llms.txt", "llms-full.txt", "llms.json")
    observed: dict[str, dict[str, object]] = {}
    for name in mutable:
        source = root / name
        target = paths.data_root / name
        observed[name] = {
            "source": str(source),
            "source_exists": source.exists() or source.is_symlink(),
            "source_is_symlink": source.is_symlink(),
            "source_target": os.readlink(source) if source.is_symlink() else None,
            "runtime_target": str(target),
            "runtime_exists": target.exists() or target.is_symlink(),
            "runtime_is_symlink": target.is_symlink(),
        }
    return {
        "root": str(root),
        "runtime_base": str(paths.runtime_base),
        "data_root": str(paths.data_root),
        "changes_applied": False,
        "observed": observed,
        "planned_actions": [
            "make DATA_ROOT mutable paths the sole physical owners",
            "point repository access paths into DATA_ROOT",
            "remove legacy DATA_ROOT/flowmory code mirror after import proof",
        ],
    }


def mutable_ownership_issues(root: Path) -> tuple[str, ...]:
    """Return mutable paths that would write outside the selected data root."""

    root = root.resolve()
    expected_owner = runtime_paths(root).data_root.resolve()
    issues: list[str] = []
    for name in ("wiki", "raw", "automation", "state", "llms.txt", "llms-full.txt", "llms.json"):
        path = root / name
        if not path.is_symlink():
            continue
        try:
            target = path.resolve(strict=False)
            target.relative_to(expected_owner)
        except (OSError, ValueError):
            issues.append(f"{name}: outside data root ({target})")
            continue
        expected_target = expected_owner / name
        if target != expected_target:
            issues.append(
                f"{name}: unexpected data owner ({target}); expected {expected_target}"
            )
    return tuple(issues)


def _ensure_runtime_target(path: Path, *, is_dir: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return
    if is_dir:
        path.mkdir(parents=True, exist_ok=True)
    else:
        path.touch()


def _replace_with_symlink(source: Path, target: Path) -> None:
    if source.is_symlink() and source.resolve() == target.resolve():
        return

    if source.exists() or source.is_symlink():
        if source.is_dir() and not source.is_symlink():
            if target.exists():
                shutil.copytree(source, target, dirs_exist_ok=True)
                shutil.rmtree(source)
            else:
                shutil.move(str(source), str(target))
        elif source.is_file() and not source.is_symlink():
            if target.exists():
                if source.read_bytes() != target.read_bytes():
                    target.write_bytes(source.read_bytes())
                source.unlink()
            else:
                shutil.move(str(source), str(target))
        else:
            source.unlink()

    source.parent.mkdir(parents=True, exist_ok=True)
    source.symlink_to(target, target_is_directory=target.is_dir())


def _mirror_runtime_tree(source: Path, target: Path) -> None:
    """Copy a source tree and prune files removed from the source."""

    shutil.copytree(source, target, dirs_exist_ok=True)
    for item in sorted(target.rglob("*"), key=lambda path: len(path.parts), reverse=True):
        relative = item.relative_to(target)
        source_item = source / relative
        if source_item.exists() or source_item.is_symlink():
            continue
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()


def materialize_runtime_layout(root: Path, *, home: Path | None = None) -> Path:
    """Compatibility-only legacy layout helper.

    New schedule generation uses :func:`materialize_data_layout` and never
    mirrors executable source into DATA_ROOT. This function remains only for
    callers that explicitly request the historical staging layout; it is not
    a scheduler or runtime authority and must not be used for cutover.
    """

    root = root.resolve()
    runtime_root = _runtime_root(root, home=home)
    runtime_root.mkdir(parents=True, exist_ok=True)
    package_source = root / "flowmory"
    package_target = runtime_root / "flowmory"

    mutable_paths = (
        ("raw", True),
        ("wiki", True),
        ("automation", True),
        ("knowledge-digest.pages", True),
        ("knowledge-digest.html", False),
        ("llms.txt", False),
        ("llms-full.txt", False),
        ("llms.json", False),
    )
    for rel_path, is_dir in mutable_paths:
        source = root / rel_path
        target = runtime_root / rel_path
        _ensure_runtime_target(target, is_dir=is_dir)
        _replace_with_symlink(source, target)
    source_config = root / "flowmory-sources.json"
    runtime_config = runtime_root / "flowmory-sources.json"
    if source_config.is_file() and source_config.resolve() != runtime_config.resolve():
        runtime_config.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_config, runtime_config)
    source_state = root / "state"
    runtime_state = runtime_root / "state"
    source_state.mkdir(parents=True, exist_ok=True)
    _replace_with_symlink(runtime_state, source_state)
    if package_source.is_dir():
        _mirror_runtime_tree(package_source, package_target)
    adapters_source = root / "adapters"
    adapters_target = runtime_root / "adapters"
    if adapters_source.is_dir() and adapters_source.resolve() != adapters_target.resolve():
        _mirror_runtime_tree(adapters_source, adapters_target)
    return runtime_root


def materialize_data_layout(
    root: Path, *, home: Path | None = None, approved: bool = False
) -> Path:
    """Move mutable data ownership after an explicit migration approval."""

    if not approved:
        raise RuntimeError(
            "mutable data migration requires approved=True; "
            "use prepare_runtime_layout() for schedule preparation"
        )

    root = root.resolve()
    runtime_root = _runtime_root(root, home=home)
    runtime_root.mkdir(parents=True, exist_ok=True)
    mutable_paths = (
        ("raw", True),
        ("wiki", True),
        ("automation", True),
        ("knowledge-digest.pages", True),
        ("knowledge-digest.html", False),
        ("llms.txt", False),
        ("llms-full.txt", False),
        ("llms.json", False),
        ("flowmory-sources.json", False),
    )
    for rel_path, is_dir in mutable_paths:
        source = root / rel_path
        target = runtime_root / rel_path
        _ensure_runtime_target(target, is_dir=is_dir)
        _replace_with_symlink(source, target)

    source_state = root / "state"
    runtime_state = runtime_root / "state"
    source_state.mkdir(parents=True, exist_ok=True)
    if runtime_state.is_symlink():
        if runtime_state.resolve() != source_state.resolve():
            raise RuntimeError(
                f"runtime state points to an unexpected owner: {runtime_state.resolve()}"
            )
        staged_state = runtime_root / f".state-migration-{os.getpid()}"
        if staged_state.exists() or staged_state.is_symlink():
            raise RuntimeError(f"state migration staging path already exists: {staged_state}")
        shutil.copytree(source_state, staged_state, symlinks=True)
        runtime_state.unlink()
        os.replace(staged_state, runtime_state)
    else:
        _ensure_runtime_target(runtime_state, is_dir=True)
    _replace_with_symlink(source_state, runtime_state)

    source_config = root / "flowmory-sources.json"
    runtime_config = runtime_root / "flowmory-sources.json"
    _ensure_runtime_target(runtime_config, is_dir=False)
    _replace_with_symlink(source_config, runtime_config)
    return runtime_root


def prepare_runtime_layout(root: Path, *, home: Path | None = None) -> Path:
    """Prepare runtime directories without changing repository ownership.

    Schedule generation must be safe to run before the approved ownership
    migration.  It may create the runtime-side directories and generated
    adapter copy, but it must not turn repository paths into links or reverse
    an existing link.  ``materialize_data_layout`` remains the explicit
    migration primitive for the approved migration step.
    """

    root = root.resolve()
    runtime_root = _runtime_root(root, home=home)
    runtime_root.mkdir(parents=True, exist_ok=True)
    for rel_path, is_dir in (
        ("raw", True),
        ("wiki", True),
        ("automation", True),
        ("knowledge-digest.pages", True),
        ("knowledge-digest.html", False),
        ("llms.txt", False),
        ("llms-full.txt", False),
        ("llms.json", False),
    ):
        _ensure_runtime_target(runtime_root / rel_path, is_dir=is_dir)

    source_config = root / "flowmory-sources.json"
    runtime_config = runtime_root / "flowmory-sources.json"
    if source_config.is_file() and not runtime_config.exists():
        runtime_config.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_config, runtime_config)

    adapters_source = root / "adapters"
    if adapters_source.is_dir():
        _mirror_runtime_tree(adapters_source, runtime_root / "adapters")
    return runtime_root


def _claim_scheduler_owner(
    runtime_root: Path,
    *,
    label: str,
    source_root: Path,
    launch_agents_plist_path: Path,
) -> None:
    """Atomically reserve one scheduled writer for a runtime data root.

    This is a forward-looking guard: it cannot discover an already-loaded
    launchd job that predates the marker, but it prevents future schedule
    commands from silently introducing a second label for the same owner.
    """

    clean_label = label.strip()
    if not clean_label:
        raise ValueError("scheduler label must be non-empty")

    owner_path = runtime_root / SCHEDULER_OWNER_PATH
    owner_path.parent.mkdir(parents=True, exist_ok=True)
    expected = {
        "schema_version": 1,
        "label": clean_label,
        "runtime_root": str(runtime_root.resolve()),
        "source_root": str(source_root.resolve()),
        "launch_agents_plist": str(launch_agents_plist_path.resolve()),
    }

    def check_existing() -> None:
        try:
            current = json.loads(owner_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"scheduler owner marker is unreadable; refusing a second writer: {owner_path}"
            ) from exc
        if not isinstance(current, dict):
            raise RuntimeError(
                f"scheduler owner marker is invalid; refusing a second writer: {owner_path}"
            )
        if current != expected:
            raise RuntimeError(
                "scheduler owner already claimed by "
                f"{current.get('label', '<unknown>')!r}; refusing writer {clean_label!r}"
            )

    try:
        fd = os.open(owner_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        check_existing()
        return

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(expected, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except Exception:
        try:
            owner_path.unlink()
        except OSError:
            pass
        raise


def default_source_groups() -> tuple[SourceGroupSpec, ...]:
    home = _home()
    app_support = home / "Library" / "Application Support"
    documents = home / "Documents"
    desktop = home / "Desktop"
    return (
        SourceGroupSpec(
            key="codex",
            title="Codex",
            target_page="wiki/entities/codex.md",
            tags=("entity", "tool", "codex", "cli"),
            sources=(
                SourceFileSpec(home / ".codex" / "AGENTS.md", "AGENTS.md"),
                SourceFileSpec(home / ".codex" / "memories" / "MEMORY.md", "MEMORY.md"),
                SourceFileSpec(home / ".codex" / "memories" / "memory_summary.md", "memory_summary.md"),
                SourceFileSpec(
                    home / ".codex" / "memories" / "extensions" / "ad_hoc" / "notes",
                    "ad_hoc_notes",
                ),
            ),
        ),
        SourceGroupSpec(
            key="claude-code",
            title="Claude Code",
            target_page="wiki/entities/claude-code.md",
            tags=("entity", "tool", "claude-code", "cli"),
            sources=(
                SourceFileSpec(home / ".claude" / "CLAUDE.md", "global-CLAUDE.md"),
                SourceFileSpec(home / ".claude" / "settings.json", "settings.json"),
                SourceFileSpec(documents / "claude-code-config" / "memory" / "MEMORY.md", "MEMORY.md"),
                SourceFileSpec(documents / "claude-code-config" / "memory", "claude-memory-folder"),
            ),
        ),
        SourceGroupSpec(
            key="cursor",
            title="Cursor",
            target_page="wiki/entities/cursor.md",
            tags=("entity", "tool", "cursor", "ide"),
            sources=(
                SourceFileSpec(home / ".cursor" / "memory" / "MEMORY.md", "MEMORY.md"),
                SourceFileSpec(home / ".cursor" / "memory-hook.json", "memory-hook.json"),
                SourceFileSpec(home / ".cursor" / "ide_state.json", "ide_state.json"),
            ),
        ),
        SourceGroupSpec(
            key="opencode",
            title="OpenCode",
            target_page="wiki/entities/opencode.md",
            tags=("entity", "tool", "opencode", "cli"),
            sources=(
                SourceFileSpec(home / ".config" / "opencode" / "AGENTS.md", "AGENTS.md"),
                SourceFileSpec(home / ".config" / "opencode" / "memory" / "MEMORY.md", "MEMORY.md"),
                SourceFileSpec(
                    home / ".config" / "opencode" / "memory" / "user-profile.md",
                    "user-profile.md",
                ),
                SourceFileSpec(
                    home / ".config" / "opencode" / "memory" / "patterns.md",
                    "patterns.md",
                ),
                SourceFileSpec(home / ".config" / "opencode" / "commands", "commands"),
                SourceFileSpec(home / ".config" / "opencode" / "README.md", "README.md"),
                SourceFileSpec(home / ".config" / "opencode" / "VALIDATION_REPORT.md", "VALIDATION_REPORT.md"),
            ),
        ),
        SourceGroupSpec(
            key="trae-solo",
            title="Trae Solo",
            target_page="wiki/entities/trae-solo.md",
            tags=("entity", "tool", "trae", "ide"),
            sources=(
                SourceFileSpec(home / ".traerules", ".traerules"),
                SourceFileSpec(app_support / "Trae" / "User" / "settings.json", "settings.json"),
                SourceFileSpec(app_support / "Trae" / "User" / "mcp.json", "mcp.json"),
            ),
        ),
        SourceGroupSpec(
            key="github-copilot",
            title="GitHub Copilot",
            target_page="wiki/entities/github-copilot.md",
            tags=("entity", "tool", "copilot", "github", "vscode"),
            sources=(
                SourceFileSpec(desktop / "Mac旧文件" / "Ethan-GitHub-Copilot-Workflow.md", "Ethan-GitHub-Copilot-Workflow.md"),
            ),
        ),
        SourceGroupSpec(
            key="vscode",
            title="VSCode",
            target_page="wiki/entities/vscode.md",
            tags=("entity", "tool", "vscode", "ide"),
            sources=(
                SourceFileSpec(home / ".vscode" / "memory" / "MEMORY.md", "MEMORY.md"),
                SourceFileSpec(home / ".vscode" / "memory" / "WORKFLOW.md", "WORKFLOW.md"),
                SourceFileSpec(home / ".vscode" / "memory" / "HIERARCHICAL_MEMORY_SYSTEM.md", "HIERARCHICAL_MEMORY_SYSTEM.md"),
                SourceFileSpec(app_support / "Code" / "User" / "settings.json", "settings.json"),
            ),
        ),
        SourceGroupSpec(
            key="kiro",
            title="Kiro",
            target_page="wiki/entities/kiro.md",
            tags=("entity", "tool", "kiro", "ide"),
            sources=(
                SourceFileSpec(home / ".kiro" / "steering", "global-steering"),
                SourceFileSpec(home / ".kiro" / "specs", "global-specs"),
                SourceFileSpec(app_support / "Kiro" / "User" / "settings.json", "settings.json"),
                SourceFileSpec(app_support / "Kiro" / "User" / "mcp.json", "mcp.json"),
            ),
        ),
        SourceGroupSpec(
            key="antigravity",
            title="Antigravity",
            target_page="wiki/entities/antigravity.md",
            tags=("entity", "tool", "antigravity", "ide"),
            sources=(
                SourceFileSpec(home / "Documents" / "antigravity" / ".agents" / "AGENTS.md", "AGENTS.md"),
                SourceFileSpec(home / "Documents" / "antigravity" / ".agents" / "GLOBAL.md", "GLOBAL.md"),
                SourceFileSpec(
                    home / "Documents" / "antigravity" / ".agents" / "ai-product-code-iteration-memory.md",
                    "ai-product-code-iteration-memory.md",
                ),
                SourceFileSpec(home / "Documents" / "antigravity" / ".memory", ".memory"),
                SourceFileSpec(home / ".agents" / "AGENTS.md", "home-AGENTS.md"),
                SourceFileSpec(home / ".agents" / "GLOBAL.md", "home-GLOBAL.md"),
            ),
        ),
        SourceGroupSpec(
            key="minimax",
            title="MiniMax",
            target_page="wiki/entities/minimax.md",
            tags=("entity", "tool", "minimax", "agent"),
            sources=(
                SourceFileSpec(home / ".minimax" / "config.yaml", "config.yaml"),
                SourceFileSpec(home / ".minimax" / "agents", "agents"),
                SourceFileSpec(home / ".minimax" / "skills", "skills"),
                SourceFileSpec(home / ".minimax" / "mcp" / "mcp.json", "mcp.json"),
                SourceFileSpec(home / ".minimax" / "recovery.json", "recovery.json"),
            ),
        ),
        SourceGroupSpec(
            key="shell",
            title="Shell",
            target_page="wiki/entities/shell.md",
            tags=("entity", "tool", "shell", "zsh"),
            sources=(
                SourceFileSpec(home / ".zshrc", ".zshrc"),
                SourceFileSpec(home / ".zprofile", ".zprofile"),
                SourceFileSpec(home / ".zshenv", ".zshenv"),
                SourceFileSpec(home / ".config" / "shell", "shell-config"),
                SourceFileSpec(home / ".config" / "zsh", "zsh-config"),
                SourceFileSpec(home / ".shell-memory.md", "shell-memory.md"),
            ),
        ),
        SourceGroupSpec(
            key="gemini-cli",
            title="Gemini CLI",
            target_page="wiki/entities/gemini-cli.md",
            tags=("entity", "tool", "gemini-cli", "cli"),
            sources=(
                # Keep the default source bounded to the user-maintained
                # instruction contract; conversation databases stay out of
                # automatic harvesting.
                SourceFileSpec(home / ".gemini" / "GEMINI.md", "GEMINI.md"),
            ),
        ),
    )



def _configured_source_groups_path(root: Path) -> Path:
    return root / "flowmory-sources.json"


def _read_configured_groups(root: Path) -> tuple[SourceGroupSpec, ...]:
    path = _configured_source_groups_path(root)
    if not path.is_file():
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    groups = payload.get("groups", [])
    if not isinstance(groups, list):
        return ()
    parsed: list[SourceGroupSpec] = []
    for item in groups:
        if not isinstance(item, dict):
            continue
        sources_payload = item.get("sources", [])
        if not isinstance(sources_payload, list):
            continue
        key = str(item.get("key", "")).strip()
        if not key:
            continue
        sources: list[SourceFileSpec] = []
        for source in sources_payload:
            if not isinstance(source, dict):
                continue
            source_path = str(source.get("path", "")).strip()
            if not source_path:
                continue
            sources.append(
                SourceFileSpec(
                    Path(source_path).expanduser(),
                    str(source.get("label") or Path(source_path).name or "source"),
                    bool(source.get("required", False)),
                )
            )
        parsed.append(
            SourceGroupSpec(
                key=key,
                title=str(item.get("title") or key),
                target_page=str(item.get("target_page") or f"wiki/entities/{key}.md"),
                tags=tuple(str(tag) for tag in item.get("tags", ["entity", "tool"])),
                sources=tuple(sources),
            )
        )
    return tuple(parsed)


def configured_source_groups(root: Path | None = None) -> tuple[SourceGroupSpec, ...]:
    groups = list(default_source_groups())
    if root is not None:
        groups.extend(_read_configured_groups(root.resolve()))
    return tuple(groups)


def render_source_groups(root: Path | None = None) -> str:
    groups = configured_source_groups(root)
    lines = ["# Source Groups", ""]
    for group in groups:
        lines.append(f"## {group.title} (`{group.key}`)")
        lines.append(f"- Target page: `{group.target_page}`")
        lines.append("- Sources:")
        for source in group.sources:
            status = "found" if _path_exists(source.path) else "missing"
            lines.append(f"  - `{source.label}` -> `{source.path}` ({status})")
        lines.append("")
    if root is not None:
        lines.append(f"Config file: `{_configured_source_groups_path(root.resolve())}`")
    return "\n".join(lines)


def _path_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _path_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _path_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _iter_files(path: Path) -> Iterable[Path]:
    try:
        for item in sorted(path.rglob("*")):
            if not _path_is_file(item):
                continue
            try:
                relative_parts = item.relative_to(path).parts
            except ValueError:
                continue
            if any(part in SNAPSHOT_SKIP_DIR_NAMES for part in relative_parts):
                continue
            yield item
    except OSError:
        return


def _read_text(path: Path) -> str:
    if not _path_is_file(path):
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _redact_snapshot_text(text: str) -> str:
    """Keep credential values out of bounded source snapshots."""

    redacted, _applied = redact_text(text)
    return redacted


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        match = re.match(r"^---\n.*?\n---\n", text, re.DOTALL)
        if match:
            return text[match.end() :]
    return text


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", text.strip().lower())
    slug = slug.strip("-._")
    return slug or "item"


def _leading_excerpt(text: str, limit: int = 14) -> list[str]:
    body = _strip_frontmatter(text)
    lines: list[str] = []
    for line_no, raw_line in enumerate(body.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("# "):
            lines.append(f"[L{line_no}] {line}")
            continue
        if line.startswith("## "):
            lines.append(f"[L{line_no}] {line}")
            continue
        if line.startswith("- ") or line.startswith("* "):
            lines.append(f"[L{line_no}] {line}")
            continue
        if line.startswith("> "):
            lines.append(f"[L{line_no}] {line}")
            continue
        if len(line) > 140:
            line = line[:140].rstrip() + "..."
        lines.append(f"[L{line_no}] {line}")
        if len(lines) >= limit:
            break
    return lines


def _snapshot_path(root: Path, group: SourceGroupSpec, source: SourceFileSpec, stamp: str) -> Path:
    target = root / "raw" / "tool-snapshots" / group.key / stamp
    if source.path.is_dir():
        return target / source.label
    return target / source.label


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _render_governance_page(root: Path, stamp: str, groups: tuple[SourceGroupSpec, ...]) -> str:
    return f"""---
title: Memory Governance
type: concept
tags: [concept, memory, governance, workflow]
sources: []
updated: {stamp}
---

# Memory Governance

This page defines the working memory lifecycle for the flowmory-first setup.

## Memory Layers

- **Working**: the current task and the active thread.
- **Session**: decisions and context that should survive the current conversation.
- **Project**: reusable project-level facts, constraints, and playbooks.
- **Global**: stable operating rules, preferences, and cross-project principles.

## Promotion Rules

- Promote only durable working style and workflow rules.
- Keep project facts and ephemeral fixes out of the global layer.
- Prefer explicit links and dated snapshots over implicit memory.
- Re-run harvest before promoting anything into durable pages.

## Tool Sources

{chr(10).join(f'- [[{group.key}]]' for group in groups)}

## See Also

- [[purpose]]
- [[overview]]
- [[workflow-policy]]
- [[memory-policy]]
- [[workflow-memory]]
- [[conflicts]]
"""


def _render_harvest_page(
    root: Path,
    stamp: str,
    groups: tuple[SourceGroupSpec, ...],
    captured: tuple[tuple[str, str, str], ...],
    missing: tuple[tuple[str, str], ...],
) -> str:
    rows = []
    for tool, label, count, path in _summarize_captured(captured):
        noun = "snapshot" if count == 1 else "snapshots"
        rows.append(f"| {tool} | {label} | {count} {noun} at `{path}` |")
    if not rows:
        rows.append("| _none_ | _none_ | _none_ |")

    missing_rows = []
    for tool, rel in missing:
        missing_rows.append(f"- {tool}: {rel}")
    if not missing_rows:
        missing_rows.append("- None")

    section_blocks: list[str] = []
    for group in groups:
        section_blocks.append(f"## {group.title}")
        source_block_found = False
        for source in group.sources:
            text = _read_text(source.path)
            if not text:
                continue
            source_block_found = True
            excerpt = _leading_excerpt(text)
            section_blocks.append(f"### {source.label}")
            section_blocks.append(f"- Source: `{source.path}`")
            if excerpt:
                safe_excerpt = [
                    line.replace("[[", "⟦⟦").replace("]]", "⟧⟧")
                    for line in excerpt[:8]
                ]
                section_blocks.append("```text")
                section_blocks.extend(safe_excerpt)
                section_blocks.append("```")
            else:
                section_blocks.append("  - _No textual excerpt available._")
        if not source_block_found:
            section_blocks.append("_No available source files were found for this tool._")
        section_blocks.append("")

    return f"""---
title: Tool Harvest
type: insight
tags: [insight, harvest, automation, memory]
sources: []
updated: {stamp}
---

# Tool Harvest

This snapshot is generated automatically from the active tool memory sources and working docs.

## Captured Sources

| Tool | Source | Snapshot |
|------|--------|----------|
{chr(10).join(rows)}

## Missing Sources

{chr(10).join(missing_rows)}

## Current Snapshot

{chr(10).join(section_blocks)}

## Memory Governance

- See [[memory-governance]] for the current layer model and promotion rules.
- Harvest before promotion, not after.
- Keep durable rules separated from temporary work threads.

## See Also

- [[overview]]
- [[purpose]]
- [[memory-governance]]
"""


def _render_group_page(
    group: SourceGroupSpec,
    stamp: str,
    source_files: tuple[SourceFileSpec, ...],
    captured_entries: tuple[tuple[str, str, str], ...],
) -> str:
    summaries = tuple(
        summary
        for summary in _summarize_captured(captured_entries)
        if summary[0] == group.key
    )
    source_paths = [path for _tool, _label, _count, path in summaries]
    source_lines = []
    for _tool, label, count, path in summaries:
        noun = "snapshot" if count == 1 else "snapshots"
        source_lines.append(f"- `{label}`: {count} {noun} -> `{path}`")
    if not source_lines:
        source_lines = [f"- `{source.path}`" for source in source_files if source.path.exists()]
    return f"""---
title: {group.title}
type: {group.tags[0] if group.tags else "entity"}
tags: [{", ".join(group.tags)}]
sources: [{", ".join(source_paths)}]
updated: {stamp}
---

# {group.title}

This page is kept fresh by `flowmory harvest`.

## Source Set

{chr(10).join(source_lines)}

## Notes

- Auto-generated from the latest source snapshot.
- Use the linked harvest snapshot for the fuller reading of current working memory.

## See Also

- [[tool-harvest]]
- [[memory-governance]]
"""


def _summarize_captured(
    captured: tuple[tuple[str, str, str], ...],
) -> tuple[tuple[str, str, int, str], ...]:
    grouped: dict[tuple[str, str], list[str]] = {}
    for tool, label, path in captured:
        grouped.setdefault((tool, label), []).append(path)

    summaries: list[tuple[str, str, int, str]] = []
    for (tool, label), paths in sorted(grouped.items()):
        unique_paths = sorted(set(paths))
        summary_path = unique_paths[0]
        if len(unique_paths) > 1:
            parts = PurePosixPath(unique_paths[0]).parts
            if len(parts) >= 5 and parts[:2] == ("raw", "tool-snapshots"):
                summary_path = PurePosixPath(*parts[:5]).as_posix()
            else:
                summary_path = PurePosixPath(unique_paths[0]).parent.as_posix()
        summaries.append((tool, label, len(unique_paths), summary_path))
    return tuple(summaries)


def _compact_historical_harvest_pages(
    root: Path,
    *,
    current_stamp: str,
) -> tuple[Path, ...]:
    """Return historical harvest pages compacted during this run."""
    insights = root / "wiki" / "insights"
    if not insights.is_dir():
        return ()

    compacted: list[Path] = []
    for page in sorted(insights.glob("tool-harvest-*.md")):
        stamp = page.stem.removeprefix("tool-harvest-")
        if stamp == current_stamp or page.stat().st_size <= HISTORICAL_HARVEST_PAGE_MAX_BYTES:
            continue
        original_bytes = page.stat().st_size
        page.write_text(
            f"""---
title: Tool Harvest {stamp}
type: insight
tags: [insight, harvest, automation, memory, archived]
sources:
  - raw/tool-snapshots
updated: {stamp}
---

# Tool Harvest {stamp}

This historical generated page was compacted after its detailed per-file list
grew beyond the bounded wiki-page limit. The source evidence remains available
under `raw/tool-snapshots/*/{stamp}/`; dependency and cache copies are excluded.

## Archive Receipt

- Original generated size: {original_bytes} bytes
- Durable conclusions remain in project memory and audited wiki pages.
- This page is retained so historical wikilinks remain valid.

## See Also

- [[tool-harvest]]
- [[memory-governance]]
""",
            encoding="utf-8",
        )
        compacted.append(page)
    return tuple(compacted)


def _launch_runner_path(label: str, root: Path) -> Path:
    return root / "automation" / "launchd" / label / "run-harvest.py"


def _installed_flowmory_path(*, home: Path | None = None) -> Path:
    """Return the non-editable runtime used by launchd and schedules.

    Prefer the concrete runtime executable over the global convenience
    wrapper. The wrapper has a development-only fallback to the checkout
    venv, which must never become an implicit launchd dependency.
    """
    base = home if home is not None else _home()
    runtime_launcher = (
        base
        / "Library"
        / "Application Support"
        / "flowmory-runtime"
        / "app"
        / "venv"
        / "bin"
        / "flowmory"
    )
    if runtime_launcher.is_file():
        return runtime_launcher

    # Keep the expected path when the runtime is absent so the generated
    # bundle is visibly unusable instead of silently falling back to source
    # checkout code through a convenience wrapper.
    return runtime_launcher


def _render_launchd_plist(
    label: str,
    root: Path,
    interval_seconds: int,
    *,
    launch_runner_path: Path,
    installed_flowmory_path: Path,
) -> str:
    stdout_path = (root / "automation" / "logs" / "harvest.out.log").resolve()
    stderr_path = (root / "automation" / "logs" / "harvest.err.log").resolve()
    wake_checks = "\n".join(
        f"    <dict><key>Minute</key><integer>{minute}</integer></dict>"
        for minute in range(0, 60, 5)
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{installed_flowmory_path}</string>
    <string>hub</string>
    <string>run-supervisor</string>
    <string>{root.resolve()}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>{interval_seconds}</integer>
  <key>StartCalendarInterval</key>
  <array>
{wake_checks}
  </array>
  <key>StandardOutPath</key>
  <string>{stdout_path}</string>
  <key>StandardErrorPath</key>
  <string>{stderr_path}</string>
</dict>
</plist>
"""


def _render_schedule_runner(
    runtime_root: Path,
    *,
    label: str,
    installed_flowmory_path: Path,
) -> str:
    return f'''"""Six-hour supervisor for the flowmory full cycle.

Generated by `flowmory schedule`. It delegates to the installed non-editable
runtime instead of importing source checkout code.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path({str(runtime_root)!r})
FLOWMORY_BIN = Path({str(installed_flowmory_path)!r})


def main() -> int:
    return subprocess.run(
        [str(FLOWMORY_BIN), "hub", "run-supervisor", str(ROOT)],
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
'''


def write_schedule_bundle(
    root: Path,
    *,
    label: str,
    interval_seconds: int = 21600,
    home: Path | None = None,
) -> ScheduleOutcome:
    root = root.resolve()
    effective_home = (home if home is not None else _home()).expanduser().resolve()
    runtime_root = prepare_runtime_layout(root, home=effective_home)
    behavior_source = root / "GLOBAL.md"
    if behavior_source.is_file():
        # Keep the executable app independent from the checkout while making
        # the reviewed behavior contract available to the runtime Context.
        write_behavior_snapshot(runtime_root, behavior_source)
    installed_flowmory_path = _installed_flowmory_path(home=effective_home)
    script_path = root / "automation" / "bin" / "run-harvest.sh"
    runner_path = root / "automation" / "bin" / "run-harvest.py"
    launch_runner_path = _launch_runner_path(label, runtime_root)
    launch_base = launch_runner_path.resolve().parent
    plist_path = root / "automation" / "launchd" / f"{label}.plist"
    launch_agents_plist_path = effective_home / "Library" / "LaunchAgents" / f"{label}.plist"

    _claim_scheduler_owner(
        runtime_root,
        label=label,
        source_root=root,
        launch_agents_plist_path=launch_agents_plist_path,
    )
    policy_path = runtime_root / "state" / "schedule-policy.json"
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        policy = {}
    if not isinstance(policy, dict):
        policy = {}
    policy.update({"interval_seconds": interval_seconds, "run_on_boot": True})
    temporary_policy = policy_path.with_suffix(".tmp")
    temporary_policy.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")
    temporary_policy.replace(policy_path)

    script_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    launch_base.mkdir(parents=True, exist_ok=True)
    launch_agents_plist_path.parent.mkdir(parents=True, exist_ok=True)
    (root / "automation" / "logs").mkdir(parents=True, exist_ok=True)

    script_path.write_text(
        f"""#!/bin/zsh
set -euo pipefail
# Full cycles remain available as `hub run-cycle`; launchd uses the supervisor.
{shlex.quote(str(installed_flowmory_path))} hub run-supervisor {shlex.quote(str(runtime_root))}
""",
        encoding="utf-8",
    )
    script_path.chmod(0o755)
    runner_text = _render_schedule_runner(
        runtime_root,
        label=label,
        installed_flowmory_path=installed_flowmory_path,
    )
    runner_path.write_text(runner_text, encoding="utf-8")
    runner_path.chmod(0o755)
    launch_runner_path.write_text(runner_text, encoding="utf-8")
    launch_runner_path.chmod(0o755)
    plist_path.write_text(
        _render_launchd_plist(
            label,
            runtime_root,
            interval_seconds,
            launch_runner_path=launch_runner_path,
            installed_flowmory_path=installed_flowmory_path,
        ),
        encoding="utf-8",
    )
    launch_agents_plist_path.write_text(plist_path.read_text(encoding="utf-8"), encoding="utf-8")
    return ScheduleOutcome(
        root=root,
        label=label,
        interval_seconds=interval_seconds,
        runtime_root=runtime_root,
        script_path=script_path,
        runner_path=runner_path,
        launch_runner_path=launch_runner_path,
        plist_path=plist_path,
        launch_agents_plist_path=launch_agents_plist_path,
    )


def load_schedule_bundle(bundle: ScheduleOutcome) -> None:
    domain = f"gui/{os.getuid()}"
    subprocess.run(
        ["launchctl", "bootout", domain, str(bundle.launch_agents_plist_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["launchctl", "bootstrap", domain, str(bundle.launch_agents_plist_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    # RunAtLoad starts the new service; kickstart -k would kill that first cycle.


def harvest_sources(root: Path, *, compile_after_sync: bool = True) -> HarvestOutcome:
    root = root.resolve()
    stamp = date.today().isoformat()
    groups = configured_source_groups(root)
    raw_root = root / "raw" / "tool-snapshots"
    captured: list[tuple[str, str, str]] = []
    missing: list[tuple[str, str]] = []

    for group in groups:
        for source in group.sources:
            if _path_is_dir(source.path):
                files = list(_iter_files(source.path))
                if not files:
                    missing.append((group.key, source.label))
                    continue
                for item in files:
                    text = _read_text(item)
                    if not text.strip():
                        missing.append((group.key, f"{source.label}/{item.name}"))
                        continue
                    rel = item.relative_to(source.path)
                    snapshot_path = raw_root / group.key / "current" / source.label / rel
                    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
                    snapshot_path.write_text(
                        _redact_snapshot_text(text),
                        encoding="utf-8",
                    )
                    captured.append((group.key, source.label, str(snapshot_path.relative_to(root))))
                continue

            if not _path_exists(source.path):
                missing.append((group.key, source.label))
                continue
            text = _read_text(source.path)
            if not text.strip():
                missing.append((group.key, source.label))
                continue
            snapshot_path = raw_root / group.key / "current" / _slugify(source.label)
            snapshot_path = snapshot_path.with_suffix(source.path.suffix or ".md")
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            snapshot_path.write_text(
                _redact_snapshot_text(text),
                encoding="utf-8",
            )
            captured.append((group.key, source.label, str(snapshot_path.relative_to(root))))

    governance_page = root / "wiki" / "concepts" / "memory-governance.md"
    governance_page.parent.mkdir(parents=True, exist_ok=True)
    governance_page.write_text(_render_governance_page(root, stamp, groups), encoding="utf-8")

    harvest_page = root / "wiki" / "insights" / "current-harvest.md"
    harvest_page.parent.mkdir(parents=True, exist_ok=True)
    harvest_page.write_text(
        _render_harvest_page(root, stamp, groups, tuple(captured), tuple(missing)),
        encoding="utf-8",
    )
    for stale_page in harvest_page.parent.glob("tool-harvest-*.md"):
        stale_page.unlink()

    for group in groups:
        target = root / group.target_page
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            _render_group_page(
                group,
                stamp,
                group.sources,
                tuple(captured),
            ),
            encoding="utf-8",
        )

    overview = root / "wiki" / "overview.md"
    if overview.exists():
        current = overview.read_text(encoding="utf-8")
        if "## Automation Status" not in current:
            current = current.rstrip() + f"""

## Automation Status

- Latest harvest: {stamp}
- Sources captured: {len(captured)}
- Missing source slots: {len(missing)}
- Workflow memory is now maintained by `flowmory harvest`.

## See Also

- [[tool-harvest]]
- [[memory-governance]]
"""
        else:
            current = re.sub(
                r"## Automation Status\n\n.*?\n## See Also\n",
                (
                    "## Automation Status\n\n"
                    f"- Latest harvest: {stamp}\n"
                    f"- Sources captured: {len(captured)}\n"
                    f"- Missing source slots: {len(missing)}\n"
                    "- Workflow memory is now maintained by `flowmory harvest`.\n\n"
                    "## See Also\n"
                ),
                current,
                flags=re.DOTALL,
            )
        overview.write_text(current, encoding="utf-8")

    sync_code, sync_message = run_raw_sync(root / "raw")
    compiled_count = 0
    if compile_after_sync:
        compile_report = compile_raw_sources(root)
        compiled_count = len([item for item in compile_report.compiled if item.changed])
    analysis = analyze_wiki(root)
    analysis_report_path = write_analysis_report(root, analysis)
    dashboard_page = write_dashboard_html(root, root / "knowledge-digest.html")
    write_ai_exports(root)

    return HarvestOutcome(
        root=root,
        captured=tuple(captured),
        missing=tuple(missing),
        snapshot_page=harvest_page,
        governance_page=governance_page,
        dashboard_page=dashboard_page,
        sync_code=sync_code,
        sync_message=sync_message,
        analysis_report_path=analysis_report_path,
        compiled_count=compiled_count,
    )
