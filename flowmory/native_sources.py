"""Named local workflow, memory and skill sources; no host configuration scan.

Adapted from LLM-WorkMem's lwm/native_discovery.py native_tool_roots and
project_source_groups. See LICENSE for attribution.
Flowmory keeps its own category/scope contract and approved-project authority.

MIT License
Copyright (c) 2026 Xuan Guo

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path


_CLAUDE_PREFIX_BYTES = 256 * 1024
_CLAUDE_PREFIX_LINES = 16
_CLAUDE_DIRECTORY_LIMIT = 2000

_READ_MARKER = re.compile(
    r'<!-- (?P<owner>LWM-READONLY-STARTUP|(?:FLOWMORY|LWM-READONLY|FLOWMORY-READONLY)(?::[A-Z0-9_-]+)?)'
    r':(?P<action>BEGIN|START|END) -->'
)


def without_read_pointers(text: str) -> str:
    """Remove generated host wiring while retaining the native evidence line numbers."""
    parts = []
    copied = 0
    opening = None
    for marker in _READ_MARKER.finditer(text):
        action, owner = marker['action'], marker['owner']
        if action == 'END':
            if opening is None or opening['owner'] != owner:
                raise ValueError('incomplete generated context block')
            parts.append('\n' * text.count('\n', opening.start(), marker.end()))
            copied = marker.end()
            opening = None
        else:
            if opening is not None:
                raise ValueError('nested generated context block')
            opening = marker
            parts.append(text[copied:marker.start()])
    if opening is not None:
        raise ValueError('incomplete generated context block')
    if not parts:
        return text
    return ''.join(parts) + text[copied:]


def native_tool_roots(home: Path, *, environment=None) -> dict[str, Path]:
    """Resolve current-machine roots, independent of restored source paths."""
    env = os.environ if environment is None else environment

    def location(key, default):
        value = Path(env[key]).expanduser() if env.get(key) else default
        return value if value.is_absolute() else default

    return {
        'codex': location('CODEX_HOME', home / '.codex'),
        'claude-code': location('CLAUDE_CONFIG_DIR', home / '.claude'),
        'opencode': location('XDG_CONFIG_HOME', home / '.config') / 'opencode',
        'antigravity': home / '.gemini',
        'deepseek-harness': home / '.dsh',
        'minimax': home / '.minimax',
        'shared-skills': home / '.agents',
    }


def _physical_directory(path: Path) -> bool:
    return path.is_absolute() and path.is_dir() and path.resolve() == path


def _workspace_for_cwd(cwd: Path, projects: dict[str, str]) -> str | None:
    if not _physical_directory(cwd):
        return None
    for parent in (cwd, *cwd.parents):
        if str(parent) in projects:
            return str(parent)
        if os.path.lexists(parent / '.git'):
            return None
    return None


def _claude_session_origin(path: Path) -> tuple[Path, tuple] | None:
    """Read only the bounded session metadata needed to bind a memory folder."""
    from flowmory.backup import _snapshot_stream
    from flowmory.source_capture import _require_materialized_source

    with _snapshot_stream(path) as (stream, info):
        _require_materialized_source(info)
        remaining = _CLAUDE_PREFIX_BYTES
        prefix = hashlib.sha256()
        for _ in range(_CLAUDE_PREFIX_LINES):
            line = stream.readline(remaining + 1)
            if not line or len(line) > remaining:
                return None
            remaining -= len(line)
            prefix.update(line)
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError) as exc:
                if not line.endswith(b"\n"):
                    raise ClaudeBindingPending("Claude session metadata is still being written") from exc
                # A malformed complete record provides no evidence of scope.
                # Other bounded records in this session may still identify it.
                continue
            if not isinstance(record, dict) or record.get('sessionId') != path.stem:
                continue
            cwd = record.get('cwd')
            if isinstance(cwd, str) and Path(cwd).is_absolute() and '\x00' not in cwd:
                return Path(cwd), (path.name, info.st_dev, info.st_ino, prefix.hexdigest(), cwd)
    return None


class ClaudeBindingPending(ValueError):
    """A transient filesystem observation cannot remove a known source."""


def _claude_folder_evidence(folder: Path) -> tuple[set[Path], str, bool]:
    from flowmory.backup import BackupSourceChangedError
    from flowmory.source_capture import SourceDatalessError

    if not _physical_directory(folder):
        raise ValueError('Claude project memory binding changed')
    before = folder.stat(follow_symlinks=False)
    paths, evidence = set(), []
    pending = False
    with os.scandir(folder) as entries:
        for index, entry in enumerate(entries):
            if index >= _CLAUDE_DIRECTORY_LIMIT:
                raise ValueError('Claude project memory evidence limit exceeded')
            if not entry.name.endswith('.jsonl'):
                continue
            if not entry.is_file(follow_symlinks=False):
                raise ValueError('Claude project session is not a regular file')
            try:
                origin = _claude_session_origin(Path(entry.path))
            except (ClaudeBindingPending, BackupSourceChangedError, SourceDatalessError, FileNotFoundError):
                pending = True
                continue
            if origin is not None:
                cwd, proof = origin
                paths.add(cwd)
                evidence.append(proof)
    after = folder.stat(follow_symlinks=False)
    if (not stat.S_ISDIR(after.st_mode)
            or (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns)):
        raise ClaudeBindingPending('Claude project memory binding changed')
    digest = hashlib.sha256(json.dumps(sorted(evidence), ensure_ascii=True).encode()).hexdigest()
    return paths, digest, pending


def _claude_project_memory(base: Path, projects: dict[str, str]):
    """Adapt LWM's Claude session evidence and unique approved workspace binding."""
    if not projects:
        return
    try:
        if not _physical_directory(base):
            return
        with os.scandir(base) as entries:
            for index, entry in enumerate(entries):
                if index >= _CLAUDE_DIRECTORY_LIMIT:
                    return
                if not entry.is_dir(follow_symlinks=False):
                    continue
                folder = Path(entry.path)
                memory = folder / 'memory'
                try:
                    if not _physical_directory(memory):
                        continue
                    paths, digest, pending = _claude_folder_evidence(folder)
                    workspaces = {_workspace_for_cwd(path, projects) for path in paths}
                except ClaudeBindingPending:
                    raise
                except (OSError, ValueError, RuntimeError):
                    continue
                if pending and (not paths or len(workspaces) == 1 and None not in workspaces):
                    raise ClaudeBindingPending('Claude project memory binding needs a new observation')
                if len(workspaces) == 1 and None not in workspaces:
                    workspace = workspaces.pop()
                    yield memory, projects[workspace], {'workspace': workspace, 'sessions_sha256': digest}
    except OSError:
        return


def check_claude_memory_binding(row: dict) -> None:
    """Do not sign a capture using stale or newly ambiguous session evidence."""
    binding = row.get('claude_binding')
    if binding is None:
        return
    memory = Path(row['path'])
    workspace = binding['workspace']
    try:
        paths, digest, pending = _claude_folder_evidence(memory.parent)
        projects = {workspace: row['project_id']}
        if (not pending and paths and digest == binding['sessions_sha256']
                and all(_workspace_for_cwd(path, projects) == workspace for path in paths)):
            return
    except (OSError, ValueError, RuntimeError):
        pass
    raise ValueError('Claude project memory binding changed')


def discover_sources(home: Path, projects: dict[str, str], *, environment=None) -> list[dict]:
    """Enumerate named resources only; project roots need local approval.

    Native memory with unknown project ownership stays inventory-only. Source
    readers, bounded scans, privacy and immutable publication remain in collection.
    """
    roots = native_tool_roots(home, environment=environment)
    rows = []

    def add(tool, base, category, names, scope='global', project_id=None):
        for name in names:
            path = base / name
            try:
                path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                # Preserve inaccessible paths for the regular capture guard
                # to report. Discovery alone does not reject their authority.
                pass
            template = category == 'skills' or name in {
                'commands', '.opencode/commands', '.agents/workflows', 'agents',
            }
            role = 'template' if template else 'rule' if category == 'workflow' else 'memory'
            row = dict(path=str(path), tool=tool, category=category,
                       scope=scope, source_role=role)
            if project_id is not None:
                row['project_id'] = project_id
            rows.append(row)

    catalogue = {
        'codex': {
            'workflow': ('AGENTS.md',),
            'memory': ('memories', 'memories_v2/memory_summary.md',
                       'memories_v2/rollout_summaries', 'memories_v2/extensions/ad_hoc/notes'),
            'skills': ('skills',),
        },
        'claude-code': {'workflow': ('CLAUDE.md', 'rules'), 'memory': ('projects',), 'skills': ('skills',)},
        'opencode': {'workflow': ('AGENTS.md', 'commands'), 'memory': ('memory',), 'skills': ('skills',)},
        'antigravity': {'workflow': ('GEMINI.md', 'config/rules'), 'memory': ('memory',), 'skills': ('skills',)},
        'deepseek-harness': {'skills': ('skills',)},
        'minimax': {'workflow': ('agents',), 'memory': ('memory',), 'skills': ('skills',)},
        'shared-skills': {'workflow': ('AGENTS.md', 'GLOBAL.md', 'rules'), 'skills': ('skills',)},
    }
    for tool, categories in catalogue.items():
        for category, names in categories.items():
            # Agent definitions and session-derived memory lack global authority.
            scope = 'unscoped' if category == 'memory' or (tool == 'minimax' and category == 'workflow') else 'global'
            add(tool, roots[tool], category, names, scope)
    for tool, base, categories in (
        ('cursor', home / '.cursor', {'workflow': ('rules',), 'memory': ('memory',), 'skills': ('skills',)}),
        ('kiro', home / '.kiro', {'workflow': ('steering',), 'memory': ('specs',), 'skills': ('skills',)}),
        ('vscode', home / '.vscode', {'memory': ('memory',)}),
        ('gemini-cli', home / '.gemini', {'workflow': ('GEMINI.md',), 'memory': ('memory',), 'skills': ('skills',)}),
        ('trae-solo', home, {'workflow': ('.traerules',)}),
        ('claude-code', home, {'workflow': ('CLAUDE.md',)}),
    ):
        for category, names in categories.items():
            add(tool, base, category, names, 'unscoped' if category == 'memory' else 'global')

    resources = {
        'workflow': ('AGENTS.md', 'GLOBAL.md', 'CLAUDE.md', 'GEMINI.md', '.codex/AGENTS.md',
                     '.claude/CLAUDE.md', '.claude/rules', '.cursor/rules', '.kiro/steering',
                     '.github/instructions', '.agents/AGENTS.md', '.agents/GLOBAL.md',
                     '.agents/rules', '.agents/workflows', '.opencode/commands'),
        'memory': ('MEMORY.md', '.memory', '.codex/memories', '.opencode/memory'),
        'skills': ('.agents/skills', '.claude/skills', '.codex/skills', '.opencode/skills',
                   '.dsh/skills', '.minimax/skills'),
    }
    approved = {}
    for name, project_id in sorted(projects.items()):
        base = Path(name)
        if (not base.is_absolute() or '..' in base.parts
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', project_id)):
            continue
        try:
            if not _physical_directory(base):
                continue
        except (OSError, RuntimeError):
            continue
        approved[name] = project_id
        for category, names in resources.items():
            add('project', base, category, names, 'project', project_id)
    claude_memory = _claude_project_memory(roots['claude-code'] / 'projects', approved)
    for memory, project_id, binding in sorted(claude_memory, key=lambda item: item[0]):
        previous = len(rows)
        add('claude-code', memory.parent, 'memory', ('memory',), 'project', project_id)
        if len(rows) > previous:
            rows[-1]['claude_binding'] = binding
    return rows
