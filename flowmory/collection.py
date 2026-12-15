"""Flowmory-owned, one-way collection of native workflow, memory and skills.

No native process, model, callback or agent-authored report is required. Source
files are read-only. Consumers read immutable, attributed projections; only the
collector publishes state. Complete documents are never silently truncated.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import stat
from collections.abc import Callable
from uuid import uuid4
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowmory.backup import _read_snapshot_file
from flowmory.context_delivery import Block, budget_for, plan_delivery
from flowmory.privacy import redact_text, sanitize_event
from flowmory.user_scope import ensure_user_scope

CONFIG = 'flowmory-collection.json'
DIRECTORY = Path('state/collection')
CATEGORIES = ('workflow', 'memory', 'skills')
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_FILES = 2000
IDENTIFIER = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$')


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


OWNED_VIEW = '<!-- FLOWMORY-COLLECTION:OWNED -->\n'


def _output_directory(root: Path, relative: Path, *, create: bool = True) -> int:
    """Bind each output ancestor, never following links into native sources."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts:
            if part in {'..', '.', ''} or Path(part).is_absolute():
                raise ValueError('invalid collection output path')
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _write_text(root: Path, relative: Path, text: str, *, owned: bool = False) -> None:
    fd = _output_directory(root, relative.parent)
    temporary = '.' + relative.name + '.' + uuid4().hex + '.tmp'
    data = text.encode('utf-8')
    try:
        try:
            previous_fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            previous_fd = None
        if previous_fd is not None:
            with os.fdopen(previous_fd, 'rb') as previous:
                if not stat.S_ISREG(os.fstat(previous.fileno()).st_mode):
                    raise ValueError('output is not a regular file')
                current = previous.read(len(data) + 1)
                if owned and not current.startswith(OWNED_VIEW.encode()):
                    raise ValueError('refusing to replace user-owned collection view')
                if current == data:
                    return
        out_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(out_fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, relative.name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass
        os.close(fd)


def _write_json(root: Path, relative: Path, payload: Any) -> None:
    _write_text(root, relative, json.dumps(payload, ensure_ascii=False, indent=2) + '\n')


def _discovery_home(root: Path) -> tuple[Path, bool]:
    path = root / 'state/demo-config.json'
    if path.exists() or path.is_symlink():
        data = json.loads(_read_snapshot_file(path, max_bytes=256 * 1024))
        if not isinstance(data, dict):
            raise ValueError('invalid demo configuration')
        if data.get('home'):
            if not isinstance(data['home'], str) or not Path(data['home']).is_absolute():
                raise ValueError('invalid isolated home')
            return Path(data['home']), True
        if data.get('demo'):
            raise ValueError('demo collection requires an isolated home')
    return Path.home(), False


def validate_runtime_root(root: Path, *, collecting: bool = True) -> None:
    """Reject native write roots; collectors also reject their own input tree."""
    from flowmory.native_sources import native_tool_roots
    root = root.expanduser().resolve()
    for name in ('state', 'wiki', 'raw', 'projects', 'automation'):
        path = root / name
        if path.is_symlink():
            raise ValueError('Runtime mutable directory is linked outside its owner')
    home, isolated = _discovery_home(root)
    if root == home.expanduser().resolve():
        raise ValueError('Runtime overlaps native sources; choose a separate data directory')
    paths = list(native_tool_roots(home, environment={} if isolated else None).values())
    configured = _config(root)
    if configured is not None:
        paths.extend(Path(row['path']) for row in configured)
    for relative in ('state/approved-project-map.json', 'flowmory-sources.json'):
        try:
            value = json.loads(_read_snapshot_file(root / relative, max_bytes=256*1024))
        except FileNotFoundError:
            continue
        if relative.endswith('approved-project-map.json'):
            if not isinstance(value, dict):
                raise ValueError('Invalid project collection approvals')
            paths.extend(Path(key).expanduser() for key in value if isinstance(key, str))
        else:
            if not isinstance(value, dict) or not isinstance(value.get('groups', []), list):
                raise ValueError('Invalid native source configuration')
            for group in value.get('groups', []):
                for source in group.get('sources', []):
                    if isinstance(source.get('path'), str):
                        paths.append(Path(source['path']).expanduser())
    for path in paths:
        # Check lexical ownership and current resolved aliases. Native links
        # are still rejected by source readers; resolution never grants access.
        for location in (path.absolute(), path.resolve()):
            if root.is_relative_to(location) or collecting and location.is_relative_to(root):
                raise ValueError('Runtime overlaps native sources; choose a separate data directory')


def _inputs_digest(root: Path, configured: list[dict] | None, *, sources_only=False) -> str:
    inputs: dict[str, Any] = {'configured': configured}
    # These inputs authorize discovery; native file content is versioned by the
    # collector, while revocation of an authorization invalidates reads at once.
    if configured is None:
        from flowmory.native_sources import native_tool_roots
        home, isolated = _discovery_home(root)
        inputs['home'] = str(home)
        inputs['native_roots'] = {key: str(path) for key, path in native_tool_roots(
            home, environment={} if isolated else None).items()}
        for name in ('flowmory-sources.json', 'state/approved-project-map.json', 'state/demo-config.json'):
            path = root / name
            inputs[name] = hashlib.sha256(_read_snapshot_file(path, max_bytes=1024 * 1024)).hexdigest() if path.exists() or path.is_symlink() else None
    else:
        approval = root / 'state/approved-project-map.json'
        if os.path.lexists(approval):
            inputs['state/approved-project-map.json'] = hashlib.sha256(
                _read_snapshot_file(approval, max_bytes=1024 * 1024)).hexdigest()
    sharing = root / 'state/workspace-sharing.json'
    if os.path.lexists(sharing):
        inputs['state/workspace-sharing.json'] = hashlib.sha256(
            _read_snapshot_file(sharing, max_bytes=1024 * 1024)).hexdigest()
    if sources_only:
        if configured is not None:
            # The normal config drops revoked rows. Pin the owner's complete
            # configuration so a real edit cannot masquerade as a revocation.
            inputs['configured'] = _config(root, filter_grants=False)
        inputs.pop('state/approved-project-map.json', None)
        inputs.pop('state/workspace-sharing.json', None)
    return _digest(inputs)


def publication_scope(root, configured):
    """Pin source selection separately from grants, without storing directory names."""
    from flowmory import project_id
    return dict(sources=_inputs_digest(root, configured, sources_only=True),
                grants=sorted(_digest(pair) for pair in project_id.active_workspace_bindings(root).items()))


def publication_allowed(root, release, captured, configured):
    """Only proven revocations may narrow an existing collection in place."""
    from flowmory import project_id
    if captured.get('config_sha256') == _inputs_digest(root, configured):
        return True
    pinned = release.get('collection_scope')
    if not isinstance(pinned, dict) or not isinstance(pinned.get('grants'), list):
        return False
    live = publication_scope(root, configured)
    if live['sources'] != pinned.get('sources'):
        return False
    before, after = set(pinned['grants']), set(live['grants'])
    revoked = {_digest(pair) for pair in project_id.revoked_workspace_bindings(root).items()}
    return after < before and before - after <= revoked


def _config(root: Path, *, filter_grants=True) -> list[dict] | None:
    path = root / CONFIG
    if not path.exists() and not path.is_symlink():
        return None
    try:
        data = json.loads(_read_snapshot_file(path, max_bytes=256 * 1024))
        rows = data['sources']
        if not isinstance(rows, list) or len(rows) > 512:
            raise ValueError('sources must be a list of at most 512 entries')
        result = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('source must be an object')
            row = dict(row)
            # Only automatic discovery supplies native session-binding evidence.
            row.pop('claude_binding', None)
            if row.get('category') not in CATEGORIES or row.get('scope') not in {'global', 'project', 'task', 'unscoped'}:
                raise ValueError('invalid category or scope')
            default_role = {'workflow': 'rule', 'memory': 'memory', 'skills': 'template'}[row['category']]
            role = row.get('source_role', default_role)
            permitted_roles = {'rule', 'template'} if row['category'] == 'workflow' else {default_role}
            if role not in permitted_roles:
                raise ValueError('invalid source role for category')
            row['source_role'] = role
            if not isinstance(row.get('path'), str):
                raise ValueError('source path must be absolute')
            path = Path(row['path']).expanduser()
            if not path.is_absolute():
                raise ValueError('source path must be absolute')
            # Bind authorization and collection to the same expanded location.
            # A HOME change must invalidate a publication from a previous user.
            row['path'] = str(path)
            for key in ('tool',):
                if not isinstance(row.get(key), str) or not IDENTIFIER.fullmatch(row[key]):
                    raise ValueError('invalid tool identity')
            for key, required in [('project_id', row['scope'] in {'project', 'task'}), ('task_id', row['scope'] == 'task')]:
                value = row.get(key)
                if required and (not isinstance(value, str) or not IDENTIFIER.fullmatch(value)):
                    raise ValueError('missing or invalid ' + key)
                if not required and value is not None:
                    raise ValueError(key + ' does not match scope')
            if type(row.get('required', False)) is not bool:
                raise ValueError('required must be boolean')
            result.append(row)
        return _filter_explicit_sources(root, result) if filter_grants else result
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError('Invalid independent collection configuration') from exc


def _workspace_source_exclusion(root: Path) -> Callable[[Path], bool] | None:
    from flowmory.project_id import active_workspace_bindings, revoked_workspace_bindings, workspace_path_is_revoked

    revoked = revoked_workspace_bindings(root)
    if not revoked:
        return None
    approved = active_workspace_bindings(root)
    return lambda path: workspace_path_is_revoked(str(path.absolute()), revoked, approved, resolve_alias=False)


def _filter_explicit_sources(root: Path, rows: list[dict]) -> list[dict]:
    """An explicit source row cannot revive an owner-managed workspace withdrawal."""
    if excluded := _workspace_source_exclusion(root):
        rows = [row for row in rows if not excluded(Path(row['path']))]
    if not os.path.lexists(root / 'state/approved-project-map.json'):
        return rows
    from flowmory.project_id import active_workspace_bindings, load_project_map

    known = load_project_map(root)
    approved = active_workspace_bindings(root)
    revoked_ids = set(known.values()) - set(approved.values())
    accepted = []
    for row in rows:
        path = Path(os.path.normpath(row['path']))
        workspace = next((str(parent) for parent in (path, *path.parents)
                          if str(parent) in known), None)
        if workspace is not None:
            workspace_id = approved.get(workspace)
            if workspace_id is None or row.get('project_id') not in (None, workspace_id):
                continue
        if row.get('project_id') in revoked_ids:
            continue
        accepted.append(row)
    return accepted


def _discover(root: Path) -> list[dict]:
    from flowmory.harvest import _read_configured_groups
    from flowmory.native_sources import discover_sources
    from flowmory.project_id import active_workspace_bindings
    home, isolated = _discovery_home(root)
    rows = discover_sources(home, active_workspace_bindings(root),
                            environment={} if isolated else None)
    # Explicit legacy source configuration remains a read-only discovery input;
    # its content has no implicit global/project/task authority.
    for group in _read_configured_groups(root):
        for source in group.sources:
            rows.append(dict(path=str(source.path), tool=group.key, category='memory',
                             scope='unscoped', required=source.required, source_role='memory'))
    if excluded := _workspace_source_exclusion(root):
        rows = [row for row in rows if not excluded(Path(row['path']))]
    return list({_digest(row): row for row in rows}.values())


def _files(path: Path, category: str, *, excluded: Callable[[Path], bool] | None = None):
    from flowmory.source_capture import SourceRejectedError, _require_materialized_source

    if excluded is not None and excluded(path):
        return
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise SourceRejectedError('unsafe_alias', path, 'symlink source is not collected')
    _require_materialized_source(info)
    if stat.S_ISREG(info.st_mode):
        if (path.suffix.lower() not in {'.md', '.mdc', '.txt'} and path.name not in {'.traerules', '.cursorrules'}) or (category == 'skills' and path.name != 'SKILL.md'):
            raise SourceRejectedError('unsupported_type', path, 'source is not a supported document')
        yield path
        return
    if not stat.S_ISDIR(info.st_mode):
        raise SourceRejectedError('unsupported_type', path, 'source is not a regular file or directory')
    from flowmory.harvest import SNAPSHOT_SKIP_DIR_NAMES
    pending, visited, count = [path], 0, 0
    while pending:
        parent = pending.pop()
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise SourceRejectedError('unsafe_alias', parent, 'symlink source member is not collected')
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('source directory changed')
        _require_materialized_source(info)
        directories, documents = [], []
        with os.scandir(parent) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_FILES * 4:
                    raise ValueError('source directory coverage limit exceeded')
                if entry.name in SNAPSHOT_SKIP_DIR_NAMES:
                    continue
                member = Path(entry.path)
                if excluded is not None and excluded(member):
                    continue
                if entry.is_symlink():
                    raise SourceRejectedError('unsafe_alias', member, 'symlink source member is not collected')
                if entry.is_dir(follow_symlinks=False):
                    directories.append(member)
                elif ((category != 'skills' or entry.name == 'SKILL.md')
                      and Path(entry.name).suffix.lower() in {'.md', '.mdc', '.txt'}):
                    if not entry.is_file(follow_symlinks=False):
                        raise SourceRejectedError('unsupported_type', member,
                                                  'source member is not a regular file')
                    documents.append(member)
        pending.extend(sorted(directories, reverse=True))
        for document in sorted(documents):
            count += 1
            if count > MAX_FILES:
                raise ValueError('source file limit exceeded')
            yield document


def _scope(row: dict) -> list:
    return [row['scope'], row.get('project_id'), row.get('task_id')]


def _render(items: list[dict], category: str, release_id: str, sources: list[dict]) -> str:
    if any(s['state'] == 'error' and s['category'] == category for s in sources):
        return OWNED_VIEW + f'# Unified {category}\nSTOP: Current sources are unavailable. Previous content is history, not current guidance.\n'
    text = OWNED_VIEW + f'# Unified {category}\n\nCollection version: {release_id}\nSource documents, with original authority and attribution retained.\n'
    for item in items:
        if item['category'] != category:
            continue
        sources = ', '.join(p['tool'] + ':' + p['path'] for p in item['provenance'])
        text += f"\n## {item['name']}\nScope: {json.dumps(_scope(item))}\nSources: {sources}\n\n{item['text']}\n"
    return text


def load(root: Path, *, release_id: str | None = None) -> dict:
    """Read an immutable publication without creating receipts or user state."""
    root = root.resolve()
    owner = ensure_user_scope(root)
    pointer = root / DIRECTORY / 'current.json'
    if release_id is None:
        if not pointer.exists():
            return {'items': [], 'sources': [], 'release_id': None, 'owner_id': owner}
        current = json.loads(_read_snapshot_file(pointer, max_bytes=4096))
        release_id = current.get('release_id') if isinstance(current, dict) else None
    if not isinstance(release_id, str) or not re.fullmatch(r'collection-[0-9a-f]{64}', release_id):
        raise ValueError('Invalid collection version')
    payload = json.loads(_read_snapshot_file(root / DIRECTORY / 'releases' / (release_id + '.json'), max_bytes=MAX_TOTAL_BYTES * 3))
    if (not isinstance(payload, dict) or payload.get('owner_id') != owner
            or payload.get('release_id') != release_id):
        raise ValueError('Collection owner or version mismatch')
    if (not isinstance(payload.get('items'), list) or not isinstance(payload.get('sources'), list)
            or not isinstance(payload.get('config_sha256'), str)):
        raise ValueError('Invalid collection payload')
    content = {k: payload[k] for k in ('owner_id', 'items', 'sources', 'config_sha256')}
    if release_id != 'collection-' + _digest(content):
        raise ValueError('Collection content hash mismatch')
    return payload


def _source_record(row: dict) -> dict:
    source_id = _digest([row['tool'], row['category'], _scope(row), row['path']])
    return {**{k: row.get(k) for k in ('tool', 'category', 'scope', 'project_id', 'task_id')},
            'id': source_id, 'state': 'ok', 'files': 0}


def _capture_row(root: Path, row: dict, *, propagate_source_errors: bool = False) -> dict:
    """Read one complete inert source inside a disposable owned read worker."""
    from flowmory.native_sources import without_read_pointers
    from flowmory.source_capture import _read_native_document

    total = files = 0
    status = _source_record(row)
    source_id = status['id']
    items = []
    path = Path(row['path']).expanduser().absolute()
    excluded = _workspace_source_exclusion(root)
    if excluded is not None and excluded(path):
        return dict(items=[], source={**status, 'state': 'withdrawn'}, read_bytes=0, read_files=0)
    try:
        if path.is_relative_to(root):
            raise ValueError('collection output cannot be its own source')
        for native in _files(path, row['category'], excluded=excluded):
            if native.absolute().is_relative_to(root):
                raise ValueError('collection output cannot be its own source')
            if sanitize_event({'files_touched': [str(native)]})[2]:
                raise ValueError('sensitive source path excluded')
            raw = _read_native_document(native, max_bytes=MAX_FILE_BYTES)
            total += len(raw)
            files += 1
            if total > MAX_TOTAL_BYTES or files > MAX_FILES:
                raise ValueError('collection scan limit exceeded')
            decoded = raw.decode('utf-8-sig').replace('\r\n', '\n').rstrip('\n')
            if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', decoded):
                raise ValueError('source contains binary control characters')
            header = decoded.lstrip('\n')
            from flowmory.dual_docs import is_flowmory_owned_text
            if (header.startswith(OWNED_VIEW)
                    or is_flowmory_owned_text(decoded)
                    or re.match(r'(?s)^(?:---\n.*?\n---\n)?<!-- FLOWMORY-COMPANION:OWNED -->', header)):
                continue
            if row['category'] != 'skills':
                decoded = without_read_pointers(decoded)
            if re.fullmatch(r'(?s)\s*---\n.*?\n---\s*', decoded):
                continue
            # Old modern Cursor files had no marker; recognize only
            # the dedicated generated filename and exact template header.
            if (native.name == 'flowmory.mdc' and header.startswith('---\ndescription: Shared personal behavior contract plus auxiliary evidence context (always apply)')
                    and '# Flowmory Context' in decoded):
                continue
            text, redactions = redact_text(decoded)
            if not text.strip():
                continue
            name = native.parent.name if native.name == 'SKILL.md' else native.name
            skill_package = {}
            if row['category'] == 'skills':
                from flowmory.skill_resources import capture_resources, MAX_RESOURCE_BYTES, MAX_RESOURCE_FILES
                match = re.search(r'(?m)^name:\s*[\"\']?([^\n\"\']+)', text[:2048])
                if match:
                    name = match[1].strip()
                captured = capture_resources(native, text,
                    max_total_bytes=min(MAX_RESOURCE_BYTES, MAX_TOTAL_BYTES - total),
                    max_count=min(MAX_RESOURCE_FILES, MAX_FILES - files), excluded=excluded)
                total += captured['read_bytes']
                files += captured['read_files']
                skill_package = {'resources': captured['resources'], 'resource_status': captured['status'],
                                 'resource_manifest_version': 1, 'authority': 'template'}
            provenance = {'tool': row['tool'], 'path': redact_text(str(native))[0],
                          'source_id': source_id, 'sha256': hashlib.sha256(raw).hexdigest(),
                          'redacted': bool(redactions), 'source_role': row['source_role']}
            identity_content = [row['category'], _scope(row), text]
            if skill_package:
                identity_content.append(skill_package)
            identity = _digest(identity_content)
            items.append(dict(id=identity, category=row['category'], scope=row['scope'],
                              project_id=row.get('project_id'), task_id=row.get('task_id'), name=name,
                              text=text, required=row.get('required', False), provenance=[provenance],
                              **skill_package))
        if not path.exists():
            status['state'] = 'missing'
            if row.get('required'):
                raise ValueError('required source is missing')
        status['files'] = len(items)
    except (OSError, ValueError) as exc:
        if propagate_source_errors:
            raise
        status['state'], status['reason'] = 'error', type(exc).__name__
        items = []
    return dict(items=items, source=status, read_bytes=total, read_files=files)


def _prepare_captured(root: Path, capture: dict) -> dict:
    """Merge, render and serialize complete candidate bodies outside writer lock."""
    configured = _config(root)
    config_sha256 = _inputs_digest(root, configured)
    owner = ensure_user_scope(root, create=False)
    try:
        previous = load(root)
    except (OSError, ValueError):
        previous = {'items': [], 'sources': [], 'release_id': None, 'owner_id': owner}
    by_id: dict[str, dict] = {}
    statuses = []
    for captured in capture['results'].values():
        status = captured['source']
        items = captured['items']
        statuses.append(status)
        for item in items:
            existing = by_id.get(item['id'])
            if existing:
                existing['required'] |= item['required']
                existing['provenance'].extend(p for p in item['provenance'] if p not in existing['provenance'])
            else:
                by_id[item['id']] = item
    values = sorted(by_id.values(), key=lambda item: item['id'])
    variants = {}
    for item in values:
        key = (item['category'], *_scope(item), item['name'].casefold())
        variants.setdefault(key, set()).add(item['id'])
    for item in values:
        item['provenance'].sort(key=lambda p: (p['tool'], p['path'], p['source_id']))
        item['variant_count'] = len(variants[(item['category'], *_scope(item), item['name'].casefold())])
    statuses.sort(key=lambda s: s['id'])
    content = dict(owner_id=owner, items=values, sources=statuses, config_sha256=config_sha256)
    release_id = 'collection-' + _digest(content)
    payload = dict(schema_version=1, release_id=release_id, **content)
    if len(json.dumps(payload, ensure_ascii=False, indent=2).encode()) > MAX_TOTAL_BYTES * 3:
        raise ValueError('serialized collection limit exceeded')
    payload_text = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    from flowmory.memory_federation import _filter_collection_items
    visible_items = _filter_collection_items(root, payload)['items']
    bodies = {category: _render(visible_items, category, release_id, statuses) for category in CATEGORIES}
    portable = _portable_snapshot(root, payload)
    portable_text = json.dumps(portable, ensure_ascii=False, indent=2) + '\n'
    if len(portable_text.encode()) > MAX_TOTAL_BYTES * 3:
        raise ValueError('portable collection limit exceeded')
    return dict(payload=payload, payload_text=payload_text, bodies=bodies,
                portable_text=portable_text, previous_release_id=previous['release_id'])


def _collection_view_version(root: Path, path: Path) -> tuple | None:
    """Prove the existing view marker and retain its no-follow file identity."""
    try:
        directory = _output_directory(root, path.parent, create=False)
    except FileNotFoundError:
        return None
    try:
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or stream.read(len(OWNED_VIEW.encode())) != OWNED_VIEW.encode():
                raise ValueError('refusing to replace user-owned collection view')
            after = os.fstat(stream.fileno())
            def version(value):
                return (value.st_dev, value.st_ino, value.st_size,
                        value.st_mtime_ns, value.st_ctime_ns, value.st_nlink)
            if version(before) != version(after):
                raise ValueError('collection view changed during ownership check')
            return version(after)
    finally:
        os.close(directory)


def _prepare_collection_outputs(root: Path, prepared: dict):
    """Stage complete collection evidence before entering the writer guard."""
    from flowmory import publication

    release_id = prepared['payload']['release_id']
    current = DIRECTORY / 'current.json'
    portable = Path('state/collection-portable.json')
    files = {
        DIRECTORY / 'releases' / (release_id + '.json'): prepared['payload_text'],
        **{Path('wiki/unified') / (category + '.md'): body
           for category, body in prepared['bodies'].items()},
        current: json.dumps({'release_id': release_id}, ensure_ascii=False, indent=2) + '\n',
        portable: prepared['portable_text'],
    }
    views = {path: _collection_view_version(root, path) for path in files
             if path.parent == Path('wiki/unified')}
    owned = {current, portable} | {path for path, version in views.items() if version is not None}
    batch = publication.prepare_data_files(root, files, owned_paths=owned)
    try:
        # Preparation may retire an orphaned staging link after a process exit.
        # Bind the fresh marker proof to its final destination snapshot, which
        # commit checks again, rather than the earlier ctime/link count.
        destinations = dict(batch.unchanged_files)
        destinations.update((entry.path, entry.destination) for entry in batch.files)
        for path in views:
            expected = destinations[path]
            version = None if expected is None else (
                expected.device, expected.inode, expected.size, expected.modified_ns,
                expected.changed_ns, expected.links)
            if _collection_view_version(root, path) != version:
                raise ValueError('collection view changed during preparation')
        return batch
    except BaseException:
        publication.cleanup_data_files(root, batch)
        raise


def _publish_captured(root: Path, capture: dict) -> dict:
    """Commit prepared collection bytes under the existing publication guard."""
    prepared = capture['_prepared']
    payload = prepared['payload']
    release_id, values, statuses = payload['release_id'], payload['items'], payload['sources']
    previous_id = prepared['previous_release_id']
    try:
        from flowmory.publication import commit_data_files
        commit_data_files(root, capture['_data_batch'])
        errors = sum(s['state'] in {'error', 'rejected'} for s in statuses)
        result = dict(status='degraded' if errors else 'ok',
                      release_id=release_id, unchanged=previous_id == release_id,
                      counts={k: sum(i['category'] == k for i in values) for k in CATEGORIES},
                      last_scan_at=datetime.now(timezone.utc).isoformat(),
                      source_count=len(statuses), errors=errors)
        _write_json(root, DIRECTORY / 'health.json', result)
        return result
    except Exception:
        try:
            _write_json(root, DIRECTORY / 'health.json', {'status': 'error', 'reason': 'collection_failed'})
        except (OSError, ValueError):
            pass
        for category in CATEGORIES:
            try:
                _write_text(root, Path('wiki/unified') / (category + '.md'),
                            OWNED_VIEW + 'STOP: Collection failed; previous content is withdrawn.\n', owned=True)
            except (OSError, ValueError):
                pass
        raise


def _health(root: Path) -> dict:
    health = root / DIRECTORY / 'health.json'
    try:
        result = json.loads(_read_snapshot_file(health, max_bytes=4*1024*1024))
    except FileNotFoundError:
        return {'status': 'not_started'}
    except (OSError, ValueError):
        return {'status': 'blocked', 'reason': 'invalid_collection_health'}
    return result if isinstance(result, dict) else {'status': 'blocked', 'reason': 'invalid_collection_health'}


def _catalog(payload: dict, *, authenticated: bool) -> dict:
    base = {'available': bool(payload['release_id']), 'release_id': payload['release_id'], 'counts': {
                k: sum(i['category'] == k for i in payload['items']) for k in CATEGORIES},
            'unscoped': sum(i['scope'] == 'unscoped' for i in payload['items']),
            'tools': sorted({p['tool'] for i in payload['items'] for p in i['provenance']})}
    if not authenticated:
        return {**base, 'documents': [], 'skills': []}
    return {**base,
            'documents': [{k: i[k] for k in ('id', 'category', 'name', 'scope', 'project_id', 'task_id', 'variant_count', 'provenance')}
                          for category in CATEGORIES for i in [v for v in payload['items'] if v['category'] == category][:20]],
            'skills': [{k: i[k] for k in ('id', 'name', 'scope', 'project_id', 'task_id', 'variant_count', 'provenance')}
                       for i in payload['items'] if i['category'] == 'skills'][:20]}


def _restored_collection(root: Path) -> dict | None:
    from flowmory.memory_federation import _filter_collection_items, _restored_snapshot

    snapshot = _restored_snapshot(root)
    if not snapshot or snapshot['collection'] is None:
        return None
    payload = snapshot['collection']
    if (not isinstance(payload, dict) or not isinstance(payload.get('items'), list)
            or not isinstance(payload.get('sources'), list)):
        raise ValueError('Restored collection is malformed')
    content = {k: payload[k] for k in ('owner_id', 'items', 'sources', 'config_sha256')}
    if payload.get('release_id') != 'collection-' + _digest(content):
        raise ValueError('Restored collection content hash mismatch')
    return _filter_collection_items(root, {**payload, 'authority': 'restored-history',
            'restore_job_id': snapshot['restore_job_id']})


def _portable_snapshot(root: Path, current: dict) -> dict:
    from flowmory.memory_federation import _filter_collection_items

    historical = _restored_collection(root)
    current = _filter_collection_items(root, current)
    publications = [historical, current] if historical else [current]
    sources = {}
    items = {}
    for publication in publications:
        healthy = {source['id'] for source in publication['sources'] if source['state'] == 'ok'}
        sources.update({source['id']: source for source in publication['sources'] if source['id'] in healthy})
        for item in publication['items']:
            origins = [p for p in item['provenance'] if p['source_id'] in healthy]
            if not origins:
                continue
            if item['id'] in items:
                existing = items[item['id']]['provenance']
                existing.extend(p for p in origins if p not in existing)
            else:
                items[item['id']] = {**item, 'provenance': list(origins)}
    variants = {}
    for item in items.values():
        key = (item['category'], *_scope(item), item['name'].casefold())
        variants.setdefault(key, set()).add(item['id'])
    for item in items.values():
        item['variant_count'] = len(variants[(item['category'], *_scope(item), item['name'].casefold())])
        item['provenance'].sort(key=lambda p: (p['tool'], p['path'], p['source_id']))
    source_ids = {origin['source_id'] for item in items.values() for origin in item['provenance']}
    content = {**{k: current[k] for k in ('owner_id', 'config_sha256')},
               'items': sorted(items.values(), key=lambda i: i['id']),
               'sources': [sources[key] for key in sorted(source_ids)]}
    return {'schema_version': 1, 'release_id': 'collection-' + _digest(content), **content}


def portable_export(root: Path) -> bytes:
    """Rebuild the portable catalog from authorized sources under the snapshot lock."""
    current = load(root)
    configured = _config(root)
    config_sha256 = _inputs_digest(root, configured)
    health = _health(root)
    if current.get('config_sha256') != config_sha256 or health['status'] in {'error', 'blocked'}:
        items, sources = [], []
        if configured is not None and health['status'] not in {'error', 'blocked'}:
            # A current explicit row can reauthorize only an exact source
            # identity with the same authority role, never its old neighbors.
            roles = {_source_record(row)['id']: row['source_role'] for row in configured}
            sources = [source for source in current['sources'] if source['id'] in roles]
            for item in current['items']:
                origins = [origin for origin in item['provenance']
                           if roles.get(origin['source_id']) == origin.get('source_role')
                           and origin['source_id'] in roles]
                if origins:
                    items.append({**item, 'provenance': origins})
        current = {**current, 'config_sha256': config_sha256, 'items': items, 'sources': sources}
    return (json.dumps(_portable_snapshot(root, current), ensure_ascii=False, indent=2) + '\n').encode()


def _catalog_block_reason(root: Path, payload: dict, health: dict, *, config_sha256=None) -> str | None:
    if health['status'] in {'error', 'blocked'}:
        return 'collection_unavailable'
    if payload.get('release_id') and payload.get('config_sha256') != (
            config_sha256 if config_sha256 is not None else _inputs_digest(root, _config(root))):
        return 'source_authority_changed'
    return None


def status(root: Path, *, authenticated: bool = True) -> dict:
    from flowmory.memory_federation import _filter_collection_items

    try:
        payload = load(root)
        result = _health(root)
        if reason := _catalog_block_reason(root, payload, result):
            payload = {'items': [], 'sources': [], 'release_id': None}
            result = {**result, 'status': 'blocked', 'reason': reason}
        else:
            payload = _filter_collection_items(root, payload)
    except (ValueError, OSError):
        payload = {'items': [], 'sources': [], 'release_id': None}
        result = {'status': 'blocked', 'reason': 'invalid_collection_authority'}
    result = {**result, 'mode': 'independent-read-only-sources', **_catalog(payload, authenticated=authenticated)}
    try:
        historical = _restored_collection(root)
        if historical is not None:
            result['restored'] = {'status': 'ok', 'authority': 'restored-history',
                                  **_catalog(historical, authenticated=authenticated)}
    except (OSError, ValueError, KeyError, TypeError):
        result['restored'] = {'status': 'error', 'available': False, 'authority': 'restored-history'}
    return result



def source_document(root: Path, item_id: str, release_id: str) -> dict:
    """Owner UI reads captured text, not arbitrary native paths or prior releases."""
    from flowmory.memory_federation import _filter_collection_items

    historical = _restored_collection(root)
    restored = historical is not None and historical['release_id'] == release_id
    payload = historical if restored else load(root)
    if payload['release_id'] != release_id or (not restored and _catalog_block_reason(root, payload, _health(root))):
        raise ValueError('Collection changed; refresh the source list')
    item = next((i for i in _filter_collection_items(root, payload)['items'] if i['id'] == item_id), None)
    if item is None:
        raise ValueError('Collected document is unavailable')
    sources = {p['source_id'] for p in item['provenance']}
    if any(s['id'] in sources and s['state'] == 'error' for s in payload['sources']):
        raise ValueError('Collected source is unavailable')
    return dict(claim_id=item_id, release_id=release_id, path=item['provenance'][0]['path'],
                content=item['text'], size=len(item['text'].encode()), captured=True,
                redacted=any(p['redacted'] for p in item['provenance']))


def _canonical_block(root: Path) -> Block | None:
    """Keep the owner-maintained central contract outside ordinary source fusion."""
    home, isolated = _discovery_home(root)
    configured = os.environ.get('FLOWMORY_GLOBAL_PATH') if not isolated else None
    path = Path(configured).expanduser() if configured else root / 'GLOBAL.md'
    excluded = _workspace_source_exclusion(root)
    if excluded is not None and excluded(path):
        return None
    if path.exists() or path.is_symlink():
        raw = _read_snapshot_file(path, max_bytes=MAX_FILE_BYTES)
    else:
        if configured:
            raise ValueError('explicit canonical source is unavailable')
        snapshot = root / 'state/behavior/current.json'
        if not snapshot.exists() and not snapshot.is_symlink():
            return None
        data = json.loads(_read_snapshot_file(snapshot, max_bytes=MAX_FILE_BYTES * 4))
        source = Path(data['source_path']).expanduser()
        if not source.is_absolute():
            source = root / source
        if excluded is not None and excluded(source):
            return None
        if isolated and not (source.is_relative_to(root) or source.is_relative_to(home)):
            raise ValueError('demo canonical source is outside isolated roots')
        raw = _read_snapshot_file(source, max_bytes=MAX_FILE_BYTES)
        if (not isinstance(data.get('text'), str) or raw.decode('utf-8') != data['text']
                or hashlib.sha256(raw).hexdigest() != data.get('sha256')):
            raise ValueError('canonical rules are stale or invalid')
    text, _ = redact_text(raw.decode('utf-8'))
    if not text.strip():
        raise ValueError('canonical rules are empty')
    return Block('rules/central-contract', text, True)



def read(root: Path, *, project_id: str | None = None, task_id: str | None = None,
         session_id: str | None = None, context_epoch: str = 'initial',
         category: str | None = None, token_budget: int | None = None,
         acknowledged: dict | None = None, release_id: str | None = None) -> dict:
    """Compatibility consumer of the sole current unified product authority."""
    from flowmory import unified_products

    packet = unified_products.read(root, project_id=project_id, task_id=task_id,
        session_id=session_id, context_epoch=context_epoch, category=category,
        token_budget=token_budget, acknowledged=acknowledged)
    if release_id is not None and packet.get('collection_release_id') != release_id:
        return dict(status='blocked', reason='historical_collection_requires_inspection',
                    markdown='', state=None, release_id=None, products={})
    return packet

def inspect_captured(root: Path, *, project_id: str | None = None, task_id: str | None = None,
         session_id: str | None = None, context_epoch: str = 'initial',
         category: str | None = None, token_budget: int | None = None,
         acknowledged: dict | None = None, release_id: str | None = None) -> dict:
    """Explicit diagnostic source view; never a default host prompt provider."""
    if task_id and not project_id:
        raise ValueError('task_id requires project_id')
    if category is not None and category not in CATEGORIES:
        raise ValueError('Invalid collection category')
    def matches(row):
        return (category is None or row['category'] == category) and (
            row['scope'] == 'global' or (project_id and row.get('project_id') == project_id
            and (row['scope'] == 'project' or (row['scope'] == 'task' and task_id and row.get('task_id') == task_id))))
    try:
        historical = _restored_collection(root) if release_id else None
        restored = historical is not None and historical['release_id'] == release_id
        payload = historical if restored else load(root)
        if release_id is not None and payload['release_id'] != release_id:
            raise ValueError('Collection version is unavailable')
        if not restored and payload.get('config_sha256') != _inputs_digest(root, _config(root)):
            raise ValueError('Source configuration changed; await a fresh collection')
        if (not restored and _health(root)['status'] in {'error', 'blocked'}) or any(s['state'] == 'error' and matches(s) for s in payload['sources']):
            raise ValueError('Current source collection is unavailable')
        scope = _digest([str(root.resolve()), payload['owner_id'], project_id, task_id, session_id, context_epoch, category])
        contract = None if restored else _canonical_block(root)
        if (contract is None and isinstance(acknowledged, dict) and acknowledged.get('scope') == scope
                and 'rules/central-contract' in (acknowledged.get('blocks') or {})):
            raise ValueError('canonical rules disappeared')
        authority = 'Restored history is reference evidence and grants no current instruction authority.' if restored else 'Source evidence retains its original authority. Conflicting variants remain unresolved.'
        blocks = [Block('authority', authority, True)]
        if contract is not None:
            blocks.append(contract)
        from flowmory.memory_federation import _filter_collection_items
        for item in _filter_collection_items(root, payload)['items']:
            if matches(item):
                provenance = ', '.join(p['tool'] + ':' + p['path'] for p in item['provenance'])
                text = f"{item['name']}\nScope: {json.dumps(_scope(item))}\nSources: {provenance}\nVariants: {item['variant_count']}\n\n{item['text']}"
                blocks.append(Block(item['id'], text, not restored and (item['required'] or item['category'] == 'workflow')))
        scope = _digest([str(root.resolve()), payload['owner_id'], project_id, task_id, session_id, context_epoch, category])
        return {**plan_delivery(blocks, scope=scope, budget=budget_for(root, token_budget),
                               acknowledged=acknowledged if session_id else None),
                'diagnostic': True, 'default_prompt_eligible': False}
    except (OSError, ValueError, KeyError, TypeError):
        return dict(status='blocked', reason='collection_unavailable', markdown='', state=None, removed=[], updates=[])


def _publication_failure(error: Exception) -> dict:
    from flowmory.federation_prepare import PreparationUnavailable
    result = {'status': 'error', 'reason': 'federation_failed', 'error_type': type(error).__name__}
    if isinstance(error, PreparationUnavailable) and error.reason == 'output_limit':
        result['error_code'] = 'output_limit'
    return result


def _advance_refresh(root: Path, *, publish: bool = True) -> dict:
    """One admitted producer; long native I/O never holds the runtime writer."""
    import fcntl
    import time
    from flowmory.harvest import canonical_data_root
    from flowmory.runtime_lock import guard
    from flowmory import source_capture, federation_prepare
    from flowmory.publication import cleanup_data_files
    root = canonical_data_root(root)
    validate_runtime_root(root)
    stages = {}
    candidate = None
    data_batch = None
    prepared = None
    publication_failure = None
    deadline = time.monotonic() + source_capture.BATCH_TIMEOUT_SECONDS
    with guard(root):
        ensure_user_scope(root, create=True)
        admission = _output_directory(root, source_capture.DIRECTORY)
    try:
        try:
            fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(status='pending', reason='refresh_busy', publication={'status': 'pending'},
                        coverage={'complete': False}, pending=True)
        with guard(root):
            binding = source_capture.source_binding(root)
            progress_path = source_capture.DIRECTORY / 'refresh.json'
            progress = source_capture._load(root / progress_path, source_capture.MAX_PROGRESS_BYTES)
            if (progress.get('binding') != binding or progress.get('publish') is not publish
                    or progress.get('complete')
                    or type(progress.get('complete')) is not bool
                    or not isinstance(progress.get('sweep_id'), str)
                    or not IDENTIFIER.fullmatch(progress['sweep_id'])):
                progress = {'binding': binding, 'sweep_id': uuid4().hex, 'complete': False,
                            'publish': publish}
            configured = _config(root)
        started = time.monotonic()
        if configured is None:
            discovery = source_capture.discover(root, deadline=deadline)
            stages['discovery_ms'] = (time.monotonic()-started)*1000
            if discovery.get('status') != 'available':
                with guard(root):
                    reason = discovery.get('reason')
                    coverage = {'complete': False}
                    if reason == 'source_count_exceeded':
                        coverage.update(total_sources=discovery['source_count'], source_limit=source_capture.MAX_SOURCES)
                    result = dict(status='pending', phase='discovering', reason=reason,
                                  sweep_id=progress['sweep_id'], coverage=coverage,
                                  publication={'status': 'pending'}, stages=stages)
                    _write_json(root, progress_path, progress)
                    _write_json(root, DIRECTORY / 'health.json', result)
                return result
            rows = discovery['rows']
        else:
            rows = configured
        started = time.monotonic()
        canonical = source_capture.capture_canonical(root, deadline=deadline)
        stages['canonical_capture_ms'] = (time.monotonic()-started)*1000

        def prepare_publication(results: dict) -> None:
            nonlocal prepared, data_batch, candidate, publication_failure
            preparation_started = time.monotonic()
            prepared = _prepare_captured(root, {'results': results})
            data_batch = _prepare_collection_outputs(root, prepared)
            if publish and (
                    prepared['payload']['items'] or (root / 'raw/tool-snapshots').exists()
                    or (root / 'raw/events/processed').exists() or (root / 'GLOBAL.md').exists()
                    or (root / 'GLOBAL.md').is_symlink() or os.environ.get('FLOWMORY_GLOBAL_PATH')
                    or (root / 'state/behavior/current.json').exists()
                    or (root / 'state/federation/release.json').exists()):
                from flowmory.memory_federation import compile_federated_memory
                try:
                    candidate = compile_federated_memory(root, _prepared_canonical=canonical,
                        _collected_override=prepared['payload'], _prepare_only=True)
                except Exception as exc:
                    publication_failure = _publication_failure(exc)
            stages['preparation_ms'] = (time.monotonic()-preparation_started)*1000

        started = time.monotonic()
        capture = source_capture.read_sources(root, rows, binding=binding,
            sweep_id=progress['sweep_id'], deadline=deadline,
            before_validation=prepare_publication if publish and canonical.get('status') == 'available' else None)
        stages.setdefault('preparation_ms', 0.0)
        stages['capture_and_validation_ms'] = max(0.0, (time.monotonic()-started)*1000 - stages['preparation_ms'])
        capture['canonical_captured_at'] = canonical.get('captured_at')
        if canonical.get('status') != 'available':
            reason = canonical.get('reason', 'canonical_unavailable')
            capture.update(status='blocked' if reason in {'source_error', 'authority_changed'} else 'pending',
                           reason='canonical_'+reason, phase='canonical_capture')
            capture['coverage'] = {**capture.get('coverage', {}), 'complete': False}
        if capture['status'] == 'ready':
            if prepared is None:
                prepare_publication(capture['results'])
            if publication_failure is not None:
                capture.update(status='pending', reason='federation_failed',
                               publication=publication_failure)
                capture['coverage'] = {**capture.get('coverage', {}), 'complete': False}
            else:
                capture.update(_prepared=prepared, _data_batch=data_batch)
        started = time.monotonic()
        with guard(root):
            if capture['status'] == 'ready':
                try:
                    source_capture.validate_canonical(root, canonical)
                    if candidate is not None:
                        federation_prepare.validate_inputs(root, candidate)
                except ValueError:
                    capture.update(status='pending', reason='preparation_inputs_changed')
                    capture['coverage'] = {**capture.get('coverage', {}), 'complete': False}
            if source_capture.source_binding(root) != binding:
                capture.update(status='blocked', reason='authority_changed')
                capture['coverage'] = {**capture.get('coverage', {}), 'complete': False}
            if capture['status'] != 'ready':
                result = {key: value for key, value in capture.items()
                          if key not in {'results', '_prepared', '_data_batch'}}
                result.setdefault('publication', {'status': 'pending' if capture['status'] == 'pending' else 'blocked'})
                result['last_scan_at'] = datetime.now(timezone.utc).isoformat()
                result['stages'] = stages
                if capture['status'] == 'blocked':
                    for category in CATEGORIES:
                        _write_text(root, Path('wiki/unified') / (category+'.md'),
                            OWNED_VIEW + 'STOP: Collection integrity or authority is unavailable.\n', owned=True)
                _write_json(root, progress_path, progress)
                _write_json(root, DIRECTORY / 'health.json', result)
                return result
            result = _publish_captured(root, capture)
            for field in ('validation_interval', 'validated_at', 'started_at', 'canonical_captured_at'):
                result[field] = capture.get(field)
            publication = {'status': 'not_required'}
            if candidate is not None:
                try:
                    compiled = federation_prepare.commit(root, candidate, inputs_checked=True)
                    publication = {key: compiled[key] for key in
                                   ('status', 'release_id', 'unchanged') if key in compiled}
                except Exception as exc:
                    publication = _publication_failure(exc)
            stages['commit_and_federation_ms'] = (time.monotonic()-started)*1000
            result.update(publication=publication, sweep_id=progress['sweep_id'],
                          stages=stages, operations=capture.get('operations', {}),
                          phase='published' if publication['status'] != 'error' else 'committing',
                          coverage=capture['coverage'], pending=[],
                          rejected_sources=capture.get('rejected_sources', {}))
            if publication['status'] == 'ok':
                _write_json(root, source_capture.DIRECTORY / 'last-published.json', {
                    'schema_version': 1, 'sweep_id': progress['sweep_id'],
                    'release_id': publication['release_id'], 'collection_release_id': result['release_id'],
                    'started_at': capture.get('started_at'), 'validated_at': capture.get('validated_at'),
                    'validation_interval': capture.get('validation_interval'),
                    'canonical_captured_at': canonical.get('captured_at'),
                    'observation_basis': 'finite_source_signature_sweep; no continuous native monitoring'})
            progress['complete'] = publication['status'] != 'error'
            _write_json(root, progress_path, progress)
            _write_json(root, DIRECTORY / 'health.json', result)
            return result
    finally:
        try:
            federation_prepare.cleanup(root, candidate)
        finally:
            try:
                if data_batch is not None:
                    cleanup_data_files(root, data_batch)
            finally:
                os.close(admission)


def collect(root: Path) -> dict:
    """Explicit collection uses the same bounded preparation and commit path."""
    return _advance_refresh(root, publish=False)


def refresh(root: Path) -> dict:
    """The only automatic collection/publication primitive."""
    from flowmory.harvest import canonical_data_root
    from flowmory.refresh_metrics import measure_attempt, start_attempt
    started = start_attempt()
    root = canonical_data_root(root)
    validate_runtime_root(root)
    with measure_attempt(root, started=started) as attempt:
        result = _advance_refresh(root)
        publication = result.get('publication', {})
        attempt['status'] = (publication['status'] if publication.get('status') in {'error', 'blocked', 'pending'}
                             else result.get('status', 'ok'))
        if attempt['status'] not in {'ok', 'pending', 'blocked', 'error', 'busy'}:
            attempt['status'] = 'ok'
        for key in ('sweep_id', 'release_id'):
            if result.get(key):
                attempt[key] = result[key]
        if publication.get('release_id'):
            attempt['release_id'] = publication['release_id']
        attempt['stages'] = result.get('stages', {})
        operations = result.get('operations', {})
        for source, target in (('captured_files', 'files'), ('captured_bytes', 'bytes'),
                               ('cache_hits', 'cache_hits')):
            if operations.get(source) is not None:
                attempt[target] = operations[source]
        pending = result.get('pending', [])
        if isinstance(pending, list):
            attempt['pending_sources'] = len(pending)
        if result.get('coverage', {}).get('complete') and publication.get('status') == 'ok':
            from flowmory.weekly_quality import run_after_refresh

            if weekly := run_after_refresh(root, result):
                result['weekly_quality'] = weekly
    result['measurement'] = {'attempt_id': attempt['attempt_id'],
                             'status': 'unavailable' if attempt.get('measurement_error') else 'recorded'}
    return result


def _scheduled_backup(root: Path) -> None:
    """A backup failure must not interrupt collection."""
    try:
        from flowmory import auto_backup
        auto_backup.run_scheduled_backup(root, force=False)
    except Exception:
        pass


def run_refresh(root: Path, *, scheduled_backup: bool = False) -> int:
    """Refresh once. Only a scheduled wake also checks the backup interval."""
    try:
        result = refresh(root)
    except Exception:
        return 1
    if scheduled_backup:
        _scheduled_backup(root)
    return 1 if (result.get('status') in {'error', 'blocked'}
                 or result.get('publication', {}).get('status') == 'error') else 0


def observe(root: Path, stop: threading.Event, *, interval: float = 30.0) -> None:
    """Own worker lifecycle; event wait allows prompt shutdown without host work."""
    import math
    from flowmory import refresh_metrics
    if not math.isfinite(interval) or interval < 1:
        raise ValueError('collection interval must be at least one second')
    if stop.is_set():
        return
    observer = None
    measurement_ok = True
    def observe_endpoint(*, stopping=False, work_measured=True):
        nonlocal observer, measurement_ok
        measurement_ok &= work_measured
        try:
            if observer is None:
                if not stopping:
                    observer = refresh_metrics.start_observer(root)
            else:
                action = refresh_metrics.stop_observer if stopping else refresh_metrics.heartbeat_observer
                action(root, observer, measurement_ok=measurement_ok)
                measurement_ok = True
        except (OSError, ValueError, TimeoutError):
            # Do not let telemetry stop collection. A fresh observer cannot
            # bridge the lost endpoint; the next durable row also retains the
            # measurement uncertainty instead of concealing an I/O failure.
            observer = None
            measurement_ok = False
    observe_endpoint()
    try:
        while not stop.is_set():
            measured = False
            remaining = interval
            try:
                result = refresh(root)
                measured = result.get('measurement', {}).get('status') == 'recorded'
                publication = result.get('publication', {})
                if publication.get('status') == 'error' and publication.get('error_code') == 'output_limit':
                    # Delay only this retry; the next refresh revalidates all inputs.
                    remaining = max(interval, 60.)
            except Exception:
                pass  # collector health retains failure; retry next scheduled scan
            _scheduled_backup(root)
            observe_endpoint(work_measured=measured)
            # Long polling intervals still produce bounded observation gaps;
            # these idle waits never become work-attempt receipts.
            while remaining > 0 and not stop.is_set():
                pause = min(60., remaining)
                stop.wait(pause)
                remaining -= pause
                observe_endpoint()
    finally:
        observe_endpoint(stopping=True)
