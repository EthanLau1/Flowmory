"""Worktree identities and owner-approved workspace bindings."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flowmory.runtime_lock import runtime_locked

GIT_REMOTE_SSH = re.compile(r"git@[^:]+:(.+?)(?:\.git)?/?$")
GIT_REMOTE_HTTPS = re.compile(r"https?://[^/]+/(.+?)(?:\.git)?/?$")
_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0"}
WORKSPACE_SHARING_PATH = Path("state/workspace-sharing.json")
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}")
_LEGACY_REMOTE_ID = re.compile(r"git-[a-f0-9]{16}")


@dataclass(frozen=True)
class ProjectIdResolution:
    project_id: str
    kind: str  # "git" | "local" | "adhoc"
    remote: str | None = None
    toplevel: str | None = None

    def render(self) -> str:
        bits = [f"id={self.project_id}", f"kind={self.kind}"]
        if self.remote:
            bits.append(f"remote={self.remote}")
        if self.toplevel:
            bits.append(f"toplevel={self.toplevel}")
        return ", ".join(bits)


def _hash_hex(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:16]


def _normalize_remote(remote: str) -> str:
    remote = remote.strip()
    if "://" in remote:
        parsed = urlsplit(remote)
        if parsed.hostname and parsed.scheme in {"http", "https", "ssh", "git"}:
            # Equal owner/repo paths at different providers do not share an origin.
            host = parsed.hostname.lower()
            port = parsed.port
            if port and port not in {22, 80, 443, 9418}:
                host += f":{port}"
            return host + "/" + parsed.path.strip('/').removesuffix('.git')
    match = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):(.+)", remote)
    if match:
        return match[1].lower() + "/" + match[2].strip('/').removesuffix('.git')
    return remote


def _run_git(cwd: Path, args: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=10,
            env={**_GIT_ENV, **dict(__import__("os").environ)},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def resolve_project_id(path: str | Path) -> ProjectIdResolution:
    """Resolve a project id without consulting the cache."""

    target = resolve_project_root(path)
    if not target.exists():
        # Even non-existent paths still get a stable id (offline-safe).
        digest = _hash_hex(str(target))
        return ProjectIdResolution(
            project_id=f"adhoc-{digest}", kind="adhoc", toplevel=str(target)
        )

    remote = _run_git(target, ["remote", "get-url", "origin"])
    if remote:
        normalized = _normalize_remote(remote)
        digest = _hash_hex(f"worktree\0{target}")
        return ProjectIdResolution(
            project_id=f"git-ws-{digest}", kind="git", remote=normalized, toplevel=str(target)
        )

    toplevel = _run_git(target, ["rev-parse", "--show-toplevel"])
    if toplevel:
        digest = _hash_hex(str(Path(toplevel).resolve()))
        return ProjectIdResolution(
            project_id=f"local-{digest}", kind="local", toplevel=str(Path(toplevel).resolve())
        )

    digest = _hash_hex(str(target))
    return ProjectIdResolution(
        project_id=f"adhoc-{digest}", kind="adhoc", toplevel=str(target)
    )


def resolve_project_root(path: str | Path) -> Path:
    """Return the Git worktree root for *path*, or its resolved directory.

    Lifecycle adapters receive whatever directory their host reports.  This
    normalizes nested folders and worktree children before either a context
    lookup or an event is written, preventing one repository from splitting
    into several path identities.
    """

    target = Path(path).expanduser().resolve()
    if not target.exists():
        return target
    candidate = target if target.is_dir() else target.parent
    toplevel = _run_git(candidate, ["rev-parse", "--show-toplevel"])
    return Path(toplevel).resolve() if toplevel else candidate


def _cache_path(root: Path) -> Path:
    from flowmory.harvest import canonical_data_root
    return canonical_data_root(root) / "state" / "project-map.json"


def _approved_cache_path(root: Path) -> Path:
    from flowmory.harvest import canonical_data_root
    return canonical_data_root(root) / "state" / "approved-project-map.json"


def _read_project_index(path: Path) -> dict[str, str]:
    """Read only the owned bounded ledger, never a redirected approval file."""
    from flowmory.backup import _read_snapshot_file
    try:
        data = json.loads(_read_snapshot_file(path, max_bytes=1024 * 1024))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def load_project_map(root: Path) -> dict[str, str]:
    return _read_project_index(_cache_path(root))


def load_approved_project_map(root: Path) -> dict[str, str]:
    return _read_project_index(_approved_cache_path(root))


def _workspace_policy(root: Path) -> tuple[dict[str, list[str]], set[str], dict[str, str]]:
    from flowmory.backup import _read_snapshot_file
    from flowmory.harvest import canonical_data_root

    path = canonical_data_root(root) / WORKSPACE_SHARING_PATH
    if not os.path.lexists(path):
        return {}, set(), {}
    try:
        state = json.loads(_read_snapshot_file(path, max_bytes=1024 * 1024))
    except FileNotFoundError:
        return {}, set(), {}
    except (OSError, ValueError) as exc:
        raise ValueError("Workspace sharing policy is unreadable") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise ValueError("Workspace sharing policy is invalid")
    groups, quarantined = state.get("shared"), state.get("quarantined")
    revoked = state.get("revoked_paths", {})
    if (
        not isinstance(groups, dict)
        or not all(
            _PROJECT_ID.fullmatch(pid)
            and isinstance(paths, list)
            and len(paths) == 2
            and paths[0] != paths[1]
            and all(isinstance(location, str) and Path(location).is_absolute() for location in paths)
            for pid, paths in groups.items()
        )
        or not isinstance(quarantined, list)
        or not all(isinstance(pid, str) and _PROJECT_ID.fullmatch(pid) for pid in quarantined)
        or not isinstance(revoked, dict)
        or not all(Path(path).is_absolute() and path == os.path.abspath(path)
                   and isinstance(pid, str) and _PROJECT_ID.fullmatch(pid)
                   for path, pid in revoked.items())
    ):
        raise ValueError("Workspace sharing policy is invalid")
    return groups, set(quarantined), revoked


def revoked_workspace_bindings(root: Path) -> dict[str, str]:
    """Remember an explicit stop separately from historical, never-approved bindings."""
    return _workspace_policy(root)[2]


def workspace_path_is_revoked(path: Any, revoked: dict[str, str], approved: dict[str, str] | None = None,
                              *, evidence_project: str | None = None, resolve_alias: bool = True) -> bool:
    """Check the nearest approval and retire old shared evidence moved to a new identity."""
    shared = isinstance(evidence_project, str) and evidence_project.startswith('shared-')
    if not (revoked or shared):
        return False

    def match(target: Path) -> bool | None:
        for candidate in (target, *target.parents):
            location = str(candidate)
            if location in revoked:
                return True
            if approved and location in approved:
                return shared and approved[location] != evidence_project
        return None

    if isinstance(path, str) and Path(path).is_absolute():
        target = Path(os.path.abspath(path))
        if (decision := match(target)) is not None:
            return decision
        if resolve_alias:
            try:
                if (resolved := target.resolve()) != target and (decision := match(resolved)) is not None:
                    return decision
            except (OSError, RuntimeError, ValueError):
                pass
    return evidence_project in revoked.values()


def _unconfirmed_groups(approved: dict[str, str], groups: dict[str, list[str]]) -> set[str]:
    locations: dict[str, set[str]] = {}
    for directory, pid in approved.items():
        locations.setdefault(pid, set()).add(directory)
    denied = {
        pid for pid, paths in locations.items()
        if len(paths) > 1 and paths != set(groups.get(pid, []))
    }
    denied.update(pid for pid, paths in groups.items() if locations.get(pid) != set(paths))
    return denied


def _legacy_remote_conflicts(known: dict[str, str]) -> set[str]:
    # The old remote-only identity was also usable through event writers that
    # cached a workspace before its collection approval. Include those paths.
    locations: dict[str, set[str]] = {}
    for address, pid in known.items():
        if _LEGACY_REMOTE_ID.fullmatch(pid):
            locations.setdefault(pid, set()).add(address)
    conflicts = set()
    for pid, addresses in locations.items():
        if len(addresses) <= 1:
            continue
        worktrees = set()
        for address in addresses:
            path = Path(address)
            parents = (path, *path.parents) if path.is_absolute() and path.is_dir() else ()
            root = next((parent for parent in parents if os.path.lexists(parent / ".git")), None)
            worktrees.add(str(root) if root is not None else address)
        if len(worktrees) > 1:
            conflicts.add(pid)
    return conflicts


def _workspace_bindings_policy(root: Path) -> tuple[dict[str, str], set[str], dict[str, str]]:
    approved = load_approved_project_map(root)
    groups, quarantined, revoked = _workspace_policy(root)
    effective = {path: pid for path, pid in approved.items() if path not in revoked}
    denied = (quarantined | _unconfirmed_groups(effective, groups)
              | _legacy_remote_conflicts({**load_project_map(root), **effective}))
    return effective, denied, revoked


def ambiguous_workspace_ids(root: Path) -> set[str]:
    """Keep unconfirmed merged identities out of active publication and delivery."""
    return _workspace_bindings_policy(root)[1]


def active_workspace_bindings(root: Path) -> dict[str, str]:
    approved, denied, _ = _workspace_bindings_policy(root)
    return {path: pid for path, pid in approved.items() if pid not in denied}


def publication_workspace_bindings(root: Path) -> dict[str, str]:
    """Keep a non-approved cache alias from replacing an approved context entry."""
    approved, denied, revoked = _workspace_bindings_policy(root)
    approved_ids = set(approved.values())
    return {path: pid for path, pid in load_project_map(root).items()
            if pid not in denied and not workspace_path_is_revoked(path, revoked, approved)
            and (pid not in approved_ids or approved.get(path) == pid)}


def approved_project_for_path(root: Path, path: str | Path) -> str | None:
    """Find a user-approved identity for this directory or one of its parents."""
    target = Path(path).expanduser().resolve()
    approved, denied, revoked = _workspace_bindings_policy(root)
    for candidate in (target, *target.parents):
        if str(candidate) in revoked:
            return None
        project_id = approved.get(str(candidate))
        if project_id:
            return project_id if project_id not in denied else None
        if os.path.lexists(candidate / ".git"):
            return None
    return None


def _save_workspace_policy(root: Path, groups: dict[str, list[str]], quarantined: set[str],
                           revoked: dict[str, str] | None = None) -> None:
    from flowmory.publication import _write_bytes

    value = {"schema_version": 1, "shared": groups, "quarantined": sorted(quarantined)}
    if revoked:
        value["revoked_paths"] = revoked
    if _workspace_policy(root) != (groups, quarantined, revoked or {}):
        from flowmory.decision_store import bump_authority
        prior_groups, prior_quarantine, prior_revoked = _workspace_policy(root)
        bump_authority(root, 'sharing', [prior_groups, sorted(prior_quarantine), prior_revoked], value)
    _write_bytes(root, WORKSPACE_SHARING_PATH, json.dumps(value, sort_keys=True).encode("utf-8"))


@runtime_locked
def approve_workspace(
    root: Path, path: str | Path, *, share_with: str | Path | None = None,
) -> ProjectIdResolution:
    """Authorize one workspace, optionally selecting a second approved worktree to share."""
    from flowmory.collection import validate_runtime_root
    from flowmory.harvest import canonical_data_root

    root = canonical_data_root(root)
    validate_runtime_root(root, collecting=False)
    resolution = resolve_project_id(path)
    target = Path(resolution.toplevel)
    if not target.is_dir() or target.is_relative_to(root) or root.is_relative_to(target):
        raise ValueError("Workspace must be a directory separate from the runtime")
    key = str(target)
    known = load_project_map(root)
    approved = load_approved_project_map(root)
    groups, quarantined, revoked = _workspace_policy(root)
    old_policy = (dict(groups), set(quarantined))
    quarantined.update(_unconfirmed_groups(approved, groups) | _legacy_remote_conflicts({**known, **approved}))

    current = approved.get(key) if key not in revoked else None
    if share_with is not None:
        other = resolve_project_id(share_with)
        peer = str(other.toplevel)
        peer_id = approved.get(peer)
        if (peer == key or peer in revoked or not peer_id or peer_id in quarantined
                or not resolution.remote or resolution.remote != other.remote):
            raise ValueError("Select another approved workspace from the same Git origin")
        pair = sorted([key, peer])
        if any(set(paths) & set(pair) and paths != pair for paths in groups.values()):
            raise ValueError("Separate the current shared workspaces before selecting a new pair")
        pid = "shared-" + _hash_hex(json.dumps([resolution.remote, pair], ensure_ascii=False))
        # Re-sharing opens a fresh identity rather than re-admitting a retired
        # scope. The retirement count is stable and survives restarts.
        generation = 1
        while pid in quarantined:
            pid = "shared-" + _hash_hex(json.dumps([resolution.remote, pair, generation], ensure_ascii=False))
            generation += 1
        groups[pid] = pair
        for location in pair:
            known[location] = approved[location] = pid
    else:
        for pid, pair in list(groups.items()):
            if key not in pair:
                continue
            groups.pop(pid)
            quarantined.add(pid)
            for location in pair:
                if location != key and approved.get(location) == pid:
                    independent = resolve_project_id(location).project_id
                    known[location] = approved[location] = independent
        pid = current if current and current not in quarantined else resolution.project_id
        known[key] = approved[key] = pid

    # Change the policy first. A group authorizes multiple paths only when
    # the entire approved map agrees with it; a partial write fails closed.
    if old_policy != (groups, quarantined):
        _save_workspace_policy(root, groups, quarantined, revoked)
    save_project_map(root, known)
    save_approved_project_map(root, approved)
    if revoked.pop(key, None) is not None:
        _save_workspace_policy(root, groups, quarantined, revoked)
    return ProjectIdResolution(pid, resolution.kind, resolution.remote, key)


def save_project_map(root: Path, mapping: dict[str, str]) -> Path:
    return _save_project_index(root, 'project-map.json', mapping)


def save_approved_project_map(root: Path, mapping: dict[str, str]) -> Path:
    return _save_project_index(root, 'approved-project-map.json', mapping)


def revoke_workspace(root: Path, exact_path: str) -> str | None:
    """Stop approval for this exact path and keep another shared path active."""
    from flowmory.runtime_lock import guard

    with guard(root):
        approved = load_approved_project_map(root)
        pid = approved.pop(exact_path, None)
        if pid is None:
            return None
        groups, quarantined, revoked = _workspace_policy(root)
        remaining_groups = {key: paths for key, paths in groups.items() if exact_path not in paths}
        _save_workspace_policy(root, remaining_groups, quarantined, {**revoked, exact_path: pid})
        try:
            save_approved_project_map(root, approved)
        except (OSError, ValueError):
            _save_workspace_policy(root, groups, quarantined, revoked)
            raise
        return pid


def _save_project_index(root: Path, name: str, mapping: dict[str, str]) -> Path:
    from flowmory.collection import validate_runtime_root
    from flowmory.harvest import canonical_data_root
    from flowmory.publication import _write_bytes
    from flowmory.runtime_lock import guard
    if name not in {'project-map.json', 'approved-project-map.json'}:
        raise ValueError('Invalid project index path')
    root = canonical_data_root(root)
    # An index write never consumes native inputs. A contained fictional
    # project/source home does not authorize writing into that child tree.
    validate_runtime_root(root, collecting=False)
    relative = Path('state') / name
    body = json.dumps(dict(sorted(mapping.items())), ensure_ascii=False, indent=2).encode('utf-8')
    with guard(root):
        if name == 'approved-project-map.json' and load_approved_project_map(root) != mapping:
            from flowmory.decision_store import bump_authority
            bump_authority(root, 'bindings', load_approved_project_map(root), mapping)
        _write_bytes(root, relative, body)
    return root / relative


def _resolve_project_binding(root: Path, path: str | Path) -> tuple[ProjectIdResolution, str | None]:
    """Return the identity and a cache key only for a previously unseen path."""
    target = Path(path).expanduser().resolve()
    project_root = resolve_project_root(path)
    resolution = resolve_project_id(project_root)
    cache = load_project_map(root)
    approved_id = approved_project_for_path(root, target)
    bound_id = approved_id or cache.get(str(target)) or cache.get(str(project_root))
    if bound_id:
        other_workspace = not approved_id and bound_id in active_workspace_bindings(root).values()
        if other_workspace or bound_id in ambiguous_workspace_ids(root):
            # Until the owner approves a new scope, retain the historical map
            # intact and avoid delivering or writing under another workspace.
            return resolution, None
        return ProjectIdResolution(bound_id, resolution.kind, resolution.remote, resolution.toplevel), None
    return resolution, str(project_root)


def resolve_bound_project(root: Path, path: str | Path) -> ProjectIdResolution:
    """Prefer approved, exact-path and Git-root bindings before deriving an ID."""
    return _resolve_project_binding(root, path)[0]


@runtime_locked
def record_project(root: Path, path: str | Path) -> ProjectIdResolution:
    """Resolve + persist a project id for ``path``."""

    resolution, key = _resolve_project_binding(root, path)
    # Existing bindings are read-only, including child IDs and inherited approvals.
    if key is None:
        return resolution
    cache = load_project_map(root)
    cache[key] = resolution.project_id
    save_project_map(root, cache)
    return resolution


@runtime_locked
def ensure_project_id(
    root: Path,
    payload: dict[str, Any],
    *,
    strict_binding: bool = False,
) -> dict[str, Any]:
    """Mutate ``payload`` in place to fill or canonicalize ``project_id``.

    Preserve existing ordinary bindings. Historical ingestion may retain a
    caller's ID; live writers reject conflicts with ``strict_binding=True``.
    Explicit approved mappings canonicalize both kinds of incoming event.
    """

    project_path = payload.get("project_path") or ""
    if not project_path:
        return payload
    provided_id = payload.get("project_id")
    key = str(Path(project_path).expanduser().resolve())
    approved_id = approved_project_for_path(root, project_path)
    if approved_id:
        payload["project_id"] = approved_id
        return payload

    if provided_id:
        cache = load_project_map(root)
        if strict_binding and provided_id in ambiguous_workspace_ids(root):
            raise ValueError("Workspace scope is ambiguous; approve the current directory again")
        if strict_binding and provided_id in active_workspace_bindings(root).values():
            raise ValueError("Project identity belongs to a different approved workspace")
        current_id = cache.get(key)
        if current_id:
            if strict_binding and current_id != str(provided_id):
                raise ValueError(f"project_id {provided_id!r} conflicts with cached binding {current_id!r}")
            return payload
        cache[key] = str(provided_id)
        save_project_map(root, cache)
        return payload

    resolution = record_project(root, project_path)
    payload["project_id"] = resolution.project_id
    return payload


__all__ = [
    "ProjectIdResolution",
    "WORKSPACE_SHARING_PATH",
    "active_workspace_bindings",
    "ambiguous_workspace_ids",
    "approve_workspace",
    "approved_project_for_path",
    "ensure_project_id",
    "load_approved_project_map",
    "load_project_map",
    "record_project",
    "resolve_bound_project",
    "resolve_project_id",
    "resolve_project_root",
    "save_approved_project_map",
    "save_project_map",
]
