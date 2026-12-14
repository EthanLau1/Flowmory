"""Bounded, fair, restartable native reads; no host or collected code executes.

Adapted from LLM-WorkMem source_capture.py (b8d25691c004fe2d07940a7fec7225bef86abb5fb2fae4168d74a7b782b6f7aa),
watch.py (542d263242ca13ffe7230320fc9dcbda506f9f5970c465a52044ad593f257de4),
and descriptor/fsync writes from managed_files.py (64a665f11bff24bf2781bb885a77c21c6f92c16cc646f7d5cc4ebdeeefb6d8a4).
Source placeholder and rejection handling follows LLM-WorkMem 822b021.
Copyright (c) 2026 Xuan Guo. MIT; see LICENSE.
Flowmory retains its own collection schema, ownership, publication and limits.
"""
from __future__ import annotations

import hashlib
import errno
import json
import math
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

SOURCE_TIMEOUT_SECONDS = 5.0
BATCH_TIMEOUT_SECONDS = 30.0
MAX_RESULT_BYTES = 96 * 1024 * 1024
MAX_PROGRESS_BYTES = 4 * 1024 * 1024
CACHE_TIMEOUT_SECONDS = 30.0
MAX_SOURCES = 512
DIRECTORY = Path('state/.native-refresh')
SOURCE_DATALESS = 'source_dataless'
# Darwin sys/stat.h. Some Python builds do not export SF_DATALESS.
_DARWIN_DATALESS_FLAG = getattr(stat, 'SF_DATALESS', 0x40000000) if sys.platform == 'darwin' else 0


class SourceDatalessError(ValueError):
    """The authorized source has no local contents yet."""


class SourceRejectedError(ValueError):
    """A lexical source boundary deterministically rejects this source."""

    def __init__(self, reason: str, path: Path, message: str):
        super().__init__(message)
        self.reason, self.path = reason, path


def _require_materialized_source(info: os.stat_result) -> None:
    if getattr(info, 'st_flags', 0) & _DARWIN_DATALESS_FLAG:
        raise SourceDatalessError(SOURCE_DATALESS)


def _read_native_document(path: Path, *, max_bytes: int) -> bytes:
    from flowmory.backup import BackupLimitError, BackupSourceChangedError, _snapshot_stream

    if _DARWIN_DATALESS_FLAG:
        _require_materialized_source(path.lstat())
    with _snapshot_stream(path) as (stream, info):
        _require_materialized_source(info)
        if info.st_size > max_bytes:
            raise BackupLimitError('Native source exceeds the size limit')
        raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise BackupLimitError('Native source exceeds the size limit')
    if len(raw) != info.st_size:
        raise BackupSourceChangedError('Native source changed during read')
    return raw


def _denial_signature(source: Path, rejected: Path, reason: str) -> str:
    """Bind the rejection to filesystem metadata without following aliases."""
    rows = []
    for path in dict.fromkeys((source, rejected)):
        fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            current = Path(path.anchor)
            for index, part in enumerate(path.parts[1:], 1):
                try:
                    current /= part
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                    identity = (str(path), index, info.st_dev, info.st_ino, info.st_mode)
                    boundary = current in (source, path) or not stat.S_ISDIR(info.st_mode)
                    rows.append((*identity, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                                if boundary else identity)
                    if current == path or not stat.S_ISDIR(info.st_mode):
                        break
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = child
                except OSError as exc:
                    rows.append((str(path), index, 'errno', exc.errno))
                    break
        finally:
            os.close(fd)
    return hashlib.sha256(json.dumps([reason, rows]).encode()).hexdigest()


def _rejected_source(row: dict, rejected: Path, reason: str) -> dict:
    from flowmory.collection import _source_record

    # Required rules, authorization boundaries and global coverage still fail
    # closed. A verified optional rejection admits no documents from that row.
    if row.get('required'):
        return _unavailable('source_error')
    source = Path(row['path'])
    if not rejected.is_absolute() or not (rejected.is_relative_to(source) or source.is_relative_to(rejected)):
        rejected = source
    return dict(status='available', signature=_denial_signature(source, rejected, reason),
                items=[], source={**_source_record(row), 'state': 'rejected', 'reason': reason},
                read_bytes=0, read_files=0)


def _unavailable(reason: str) -> dict:
    return {'status': 'unavailable', 'reason': reason}


def _validate_result(value: Any, job: str) -> dict:
    if not isinstance(value, dict):
        return _unavailable('invalid_result')
    if value.get('status') == 'unavailable':
        if (job == 'discover' and value.get('reason') == 'source_count_exceeded'
                and type(value.get('source_count')) is int and value['source_count'] > MAX_SOURCES):
            return value
        return _unavailable(str(value.get('reason', 'read_error')))
    if job == 'source_cache':
        if (value.get('status') != 'available'
                or any(not isinstance(value.get(name), dict) or len(value[name]) > (513 if name == 'failures' else 512)
                       for name in ('results', 'metadata', 'verified', 'failures'))
                or any(not isinstance(value.get(name), list) or len(value[name]) > 512
                       or any(not isinstance(key, str) for key in value[name])
                       for name in ('pending', 'validation_pending', 'write_keys'))):
            return _unavailable('invalid_result')
        return value
    if job == 'federation_prepare':
        return value if value.get('status') == 'available' and isinstance(value.get('prepared'), dict) else _unavailable('invalid_result')
    if job == 'native_hash':
        if (set(value) != {'status', 'sha256', 'bytes'} or value.get('status') != 'available'
                or not isinstance(value.get('sha256'), str) or len(value['sha256']) != 64
                or any(c not in '0123456789abcdef' for c in value['sha256'])
                or type(value.get('bytes')) is not int or value['bytes'] < 0):
            return _unavailable('invalid_result')
        return value
    if job == 'canonical':
        canonical = value.get('canonical')
        if (value.get('status') != 'available' or not isinstance(value.get('authority'), str)
                or value.get('selection') is not None and not isinstance(value['selection'], str)):
            return _unavailable('invalid_result')
        if canonical is not None and (
                not isinstance(canonical, dict) or not isinstance(canonical.get('text'), str)
                or len(canonical['text'].encode()) > 256*1024
                or hashlib.sha256(canonical['text'].encode()).hexdigest() != canonical.get('sha256')):
            return _unavailable('invalid_result')
        return value
    if job == 'discover':
        return value if isinstance(value.get('rows'), list) and len(value['rows']) <= MAX_SOURCES else _unavailable('invalid_result')
    if not isinstance(value.get('signature'), str):
        return _unavailable('invalid_result')
    if value.get('status') not in {'available', 'missing', 'unchanged'}:
        return _unavailable('invalid_result')
    if value.get('status') == 'unchanged' or job == 'signature':
        return value
    if (value.get('status') != 'available' or not isinstance(value.get('items'), list)
            or not isinstance(value.get('source'), dict)
            or type(value.get('read_bytes')) is not int or type(value.get('read_files')) is not int
            or value['read_bytes'] < 0 or value['read_files'] < 0):
        return _unavailable('invalid_result')
    return value


def _identity(path: Path) -> str:
    # The snapshot reader binds ancestors; signatures must not bless links.
    from flowmory.backup import _snapshot_stream
    with _snapshot_stream(path) as (_, info):
        _require_materialized_source(info)
        return f'{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}'


def _source_signature(row: dict, *, root: Path | None = None) -> str:
    """Bind full lexical membership, inode/version, and skill resource closure."""
    from flowmory.collection import _files, _workspace_source_exclusion, MAX_TOTAL_BYTES, MAX_FILES, MAX_FILE_BYTES
    path = Path(row['path'])
    excluded = _workspace_source_exclusion(root) if root is not None else None
    if excluded is not None and excluded(path):
        return 'withdrawn'
    if 'claude_binding' in row:
        from flowmory.native_sources import check_claude_memory_binding
        check_claude_memory_binding(row)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 'missing'
    if stat.S_ISLNK(info.st_mode):
        raise SourceRejectedError('unsafe_alias', path, 'source links are not permitted')
    _require_materialized_source(info)
    before = f'{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}'
    entries, total, count = [before], 0, 0
    for native in _files(path, row['category'], excluded=excluded):
        current = native.lstat()
        _require_materialized_source(current)
        total += current.st_size
        count += 1
        if current.st_size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or count > MAX_FILES:
            raise ValueError('source coverage limit exceeded')
        entries.append(str(native.relative_to(path) if path.is_dir() else native.name) + ':' + _identity(native))
        if row['category'] == 'skills':
            from flowmory.skill_resources import capture_resources, MAX_RESOURCE_BYTES, MAX_RESOURCE_FILES
            text = _read_native_document(native, max_bytes=MAX_FILE_BYTES).decode('utf-8')
            closure = capture_resources(native, text,
                max_total_bytes=min(MAX_RESOURCE_BYTES, MAX_TOTAL_BYTES-total),
                max_count=min(MAX_RESOURCE_FILES, MAX_FILES-count), excluded=excluded)
            total += closure['read_bytes']
            count += closure['read_files']
            # Bodies/hashes and explicit missing/excluded statuses are part of
            # the complete inert closure, never permission to execute a skill.
            entries.append(json.dumps(closure, sort_keys=True, ensure_ascii=False))
    info = path.lstat()
    _require_materialized_source(info)
    after = f'{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}'
    if before != after:
        raise ValueError('source changed during signature')
    return hashlib.sha256('\n'.join(entries).encode()).hexdigest()


def _stop_worker(child) -> None:
    try:
        if os.name == "posix":
            os.killpg(child.pid, signal.SIGKILL)
        else:
            child.kill()
    except (ProcessLookupError, PermissionError):
        pass
    try:
        child.wait(timeout=.25)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=.25)


@contextmanager
def _result_streams():
    """Reader seeks must never move the worker's independent stdout cursor."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'source-results.jsonl'
        with path.open('w+b') as writer, path.open('rb') as reader:
            yield writer, reader


def _read_many(requests, *, source_timeout, deadline):
    """One isolated interpreter streams completed slots; blocked reads are killed."""
    results = {}
    pending = list(requests)
    package_root = str(Path(__file__).parent.parent)
    code = (f"import sys;sys.path.insert(0,{package_root!r});"
            "from flowmory.source_capture import _worker;raise SystemExit(_worker())")
    environment = os.environ.copy()
    environment.pop("FLOWMORY_RUNTIME_GUARD_FD", None)
    while pending and time.monotonic() < deadline:
        with tempfile.TemporaryFile() as input_file, _result_streams() as (output_file,result_file):
            input_file.write(json.dumps({"requests":pending},ensure_ascii=False).encode())
            input_file.seek(0)
            try:
                child = subprocess.Popen([sys.executable,"-I","-B","-c",code],stdin=input_file,
                    stdout=output_file,stderr=subprocess.DEVNULL,env=environment,
                    close_fds=True,start_new_session=os.name == "posix")
            except OSError:
                results[pending[0]['key']] = _unavailable("worker_unavailable")
                pending = pending[1:]
                continue
            active = pending[0]
            active_started = time.monotonic()
            position, buffer, reason = 0, b"", None
            try:
                while True:
                    result_file.seek(0,os.SEEK_END)
                    size = result_file.tell()
                    if size > MAX_RESULT_BYTES:
                        reason = "output_limit"
                        break
                    result_file.seek(position)
                    data = result_file.read()
                    position += len(data)
                    buffer += data
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n",1)
                        try:
                            value = json.loads(line)
                        except (ValueError,UnicodeError):
                            reason = "invalid_result"
                            break
                        if isinstance(value,dict) and value.get('started') in {r['key'] for r in pending}:
                            active = next(r for r in pending if r['key'] == value['started'])
                            active_started = time.monotonic()
                        elif isinstance(value,dict) and value.get('key') in {r['key'] for r in pending}:
                            request = next(r for r in pending if r['key'] == value['key'])
                            result = _validate_result(value.get('result'),request['job'])
                            results[request['key']] = result
                            pending.remove(request)
                            if pending:
                                active = pending[0]
                                active_started = time.monotonic()
                        elif len(pending) == 1:
                            # Also accepts the historical single-result protocol.
                            results[active['key']] = _validate_result(value,active['job'])
                            pending.remove(active)
                        else:
                            reason = "invalid_result"
                            break
                    if reason or not pending:
                        break
                    if child.poll() is not None:
                        # A final flush can land between the stdout read and
                        # exit polling. Drain those bytes before deciding EOF.
                        result_file.seek(0, os.SEEK_END)
                        if result_file.tell() > position:
                            continue
                        if buffer.strip():
                            try:
                                value = json.loads(buffer)
                                if isinstance(value, dict) and 'key' in value:
                                    if value.get('key') != active['key'] or 'result' not in value:
                                        reason = "invalid_result"
                                    else:
                                        results[active['key']] = _validate_result(value['result'], active['job'])
                                        pending.remove(active)
                                else:
                                    results[active['key']] = _validate_result(value,active['job'])
                                    pending.remove(active)
                            except (ValueError,UnicodeError):
                                reason = "output_limit" if size == MAX_RESULT_BYTES else "invalid_result"
                        elif active['key'] not in results:
                            reason = ("output_limit" if size == MAX_RESULT_BYTES else
                                      "worker_failed" if child.returncode else "invalid_result")
                        break
                    now = time.monotonic()
                    if now >= deadline or now-active_started >= source_timeout:
                        reason = "timeout"
                        break
                    time.sleep(min(.005,deadline-now))
            finally:
                if child.poll() is None:
                    if not pending:
                        try:
                            child.wait(timeout=.25)
                        except subprocess.TimeoutExpired:
                            _stop_worker(child)
                    else:
                        _stop_worker(child)
                else:
                    child.wait()
            if reason and active in pending:
                results[active['key']] = _unavailable(reason)
                pending.remove(active)
    for request in pending:
        results[request['key']] = _unavailable("batch_timeout")
    return results


def source_binding(root: Path) -> str:
    """Bind safety authority separately from ordinary native content versions."""
    from flowmory.collection import _config, _inputs_digest, _digest, MAX_FILE_BYTES, MAX_TOTAL_BYTES, MAX_FILES
    from flowmory.backup import _read_snapshot_file, MANIFEST_FILENAME
    from flowmory.user_scope import ensure_user_scope
    versions = {}
    # State directory replacement detects restore even if authority bytes match.
    for relative in ('state', 'state/user-scope.json'):
        try:
            info = (root / relative).lstat()
            versions[relative] = [info.st_dev, info.st_ino]
        except FileNotFoundError:
            versions[relative] = None
    for relative in ('state/approved-project-map.json', 'state/local-withdrawn-ledger.json',
                     'state/federation/config.json', 'state/federation/withdrawn.json',
                     MANIFEST_FILENAME):
        path = root / relative
        try:
            versions[relative] = hashlib.sha256(_read_snapshot_file(path, max_bytes=4*1024*1024)).hexdigest()
        except FileNotFoundError:
            versions[relative] = None
    try:
        capture = json.loads(_read_snapshot_file(root / 'state/native-capture.json', max_bytes=4*1024*1024))
    except FileNotFoundError:
        capture = {}
    if not isinstance(capture, dict):
        raise ValueError('Native capture authority must be an object')
    excluded = capture.get('excluded_paths')
    if excluded is None:
        excluded = {}
    if (not isinstance(excluded, dict)
            or any(not isinstance(key, str) or not isinstance(value, str) for key, value in excluded.items())):
        raise ValueError('Invalid native capture exclusions')
    # Body revisions are freshness inputs, not a reason to discard an entire
    # safety sweep. Native-path withdrawals do change its authority.
    versions['native_capture_excluded_paths'] = excluded
    return _digest([ensure_user_scope(root, create=False), _inputs_digest(root, _config(root)), versions,
                    {'capture_policy_version': 4, 'file_bytes': MAX_FILE_BYTES,
                     'total_bytes': MAX_TOTAL_BYTES, 'files': MAX_FILES}])


def hash_native_files(root: Path, tool_id: str, project: Path, paths, *,
                      source_timeout: float | None = None, batch_timeout: float | None = None,
                      deadline: float | None = None) -> dict[str, dict]:
    """Hash only the retained binding's expected files; never return their text."""
    source_timeout = SOURCE_TIMEOUT_SECONDS if source_timeout is None else source_timeout
    batch_timeout = BATCH_TIMEOUT_SECONDS if batch_timeout is None else batch_timeout
    if (not math.isfinite(source_timeout) or not 0 < source_timeout <= SOURCE_TIMEOUT_SECONDS
            or not math.isfinite(batch_timeout) or not 0 <= batch_timeout <= BATCH_TIMEOUT_SECONDS
            or deadline is not None and not math.isfinite(deadline)):
        raise ValueError('Native proof read budgets must be finite and bounded')
    paths = tuple(paths)
    if len(paths) > 16 or any(not isinstance(path, Path) or not path.is_absolute() for path in paths):
        raise ValueError('Invalid native proof file set')
    deadline = min(time.monotonic()+batch_timeout, deadline) if deadline is not None else time.monotonic()+batch_timeout
    requests = [{'key': hashlib.sha256(str(path).encode()).hexdigest(), 'job': 'native_hash',
                 'root': str(root), 'tool_id': tool_id, 'project': str(project), 'path': str(path)} for path in paths]
    result = _read_many(requests, source_timeout=source_timeout, deadline=deadline)
    return {str(path): result[request['key']] for path, request in zip(paths, requests)}


def _native_hash(request: dict) -> dict:
    """Fixed inert job: unchanged binding path/permission checks, streamed SHA."""
    from flowmory import local_tools
    from flowmory.backup import _snapshot_stream
    from flowmory.tool_registry import ToolRegistry
    root = Path(request['root'])
    definition = ToolRegistry.load(root).resolve(request['tool_id'])
    if definition is None or not definition.enabled or definition.tool_id not in local_tools._PROJECT_RULES:
        return _unavailable('unsupported_binding')
    project = local_tools._safe_project(root, Path(request['project']))
    if str(project) != request['project']:
        return _unavailable('project_changed')
    expected = [project / relative for relative in local_tools._PROJECT_RULES[definition.tool_id]]
    path = Path(request['path'])
    if path not in expected:
        return _unavailable('invalid_result')
    local_tools._safe_file(project, path)
    digest, total = hashlib.sha256(), 0
    try:
        with _snapshot_stream(path) as (stream, _info):
            while chunk := stream.read(1024*1024):
                total += len(chunk)
                digest.update(chunk)
    except FileNotFoundError:
        return _unavailable('missing')
    return {'status': 'available', 'sha256': digest.hexdigest(), 'bytes': total}


def canonical_authority(root: Path) -> str:
    """Recheck only owned selector state under commit, never external content."""
    from flowmory.collection import _digest, _discovery_home
    from flowmory.backup import _read_snapshot_file
    home, isolated = _discovery_home(root)
    selection = os.environ.get('FLOWMORY_GLOBAL_PATH') if not isolated else None
    state = {'root': str(root.resolve()), 'home': str(home), 'isolated': isolated, 'selection': selection}
    for name in ('state/behavior/current.json', 'state/user-scope.json',
                 'state/approved-project-map.json', 'state/workspace-sharing.json'):
        try:
            state[name] = hashlib.sha256(_read_snapshot_file(root / name, max_bytes=1024*1024)).hexdigest()
        except FileNotFoundError:
            state[name] = None
    # The runtime-local fallback is cheap owned metadata. External native file
    # consistency is the bounded worker's finite observation, not a guard read.
    if selection is None:
        try:
            info = (root / 'GLOBAL.md').lstat()
            state['local_contract'] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        except FileNotFoundError:
            state['local_contract'] = None
    return _digest(state)


def validate_canonical(root: Path, prepared: dict) -> None:
    try:
        valid = (_validate_result(prepared, 'canonical').get('status') == 'available'
                 and prepared.get('authority') == canonical_authority(root))
    except (OSError, ValueError) as exc:
        raise ValueError('Canonical source selection is invalid or unreadable') from exc
    if not valid:
        raise ValueError('Canonical source selection or authority changed')


def capture_canonical(root: Path, *, source_timeout: float = SOURCE_TIMEOUT_SECONDS,
                      batch_timeout: float = BATCH_TIMEOUT_SECONDS, deadline: float | None = None) -> dict:
    """Capture the complete protected contract through the fixed read worker."""
    from flowmory.collection import _discovery_home
    if (not math.isfinite(source_timeout) or source_timeout <= 0
            or not math.isfinite(batch_timeout) or batch_timeout < 0
            or deadline is not None and not math.isfinite(deadline)):
        raise ValueError('canonical read budgets must be finite and nonnegative')
    try:
        home, isolated = _discovery_home(root)
        authority = canonical_authority(root)
    except (OSError, ValueError):
        return _unavailable('source_error')
    selection = os.environ.get('FLOWMORY_GLOBAL_PATH') if not isolated else None
    request = {'key': 'canonical', 'job': 'canonical', 'root': str(root), 'home': str(home),
               'isolated': isolated, 'selection': selection, 'authority': authority}
    deadline = min(time.monotonic()+batch_timeout, deadline) if deadline is not None else time.monotonic()+batch_timeout
    value = _read_many([request], source_timeout=source_timeout, deadline=deadline)['canonical']
    if value.get('status') == 'available':
        try:
            validate_canonical(root, value)
        except ValueError:
            return _unavailable('source_error')
    return value


def discover(root: Path, *, deadline: float, source_timeout: float = SOURCE_TIMEOUT_SECONDS) -> dict:
    from flowmory.collection import _discovery_home
    home, isolated = _discovery_home(root)
    return _read_many([{'key': 'discovery', 'job': 'discover', 'root': str(root),
                        'home': str(home), 'isolated': isolated}],
                      source_timeout=source_timeout, deadline=deadline)['discovery']


def _load(path: Path, limit: int) -> dict:
    from flowmory.backup import _read_snapshot_file
    try:
        result = json.loads(_read_snapshot_file(path, max_bytes=limit))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _valid_sweep(state: dict, keys: list[str], binding: str) -> bool:
    """Scratch corruption triggers a fresh bounded sweep, never native repair."""
    def finite(value):
        return type(value) in {int, float} and math.isfinite(value) and value >= 0
    def digest(value):
        return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)
    def queue(value):
        return (isinstance(value, list) and len(value) <= len(keys)
                and all(isinstance(key, str) and key in keys for key in value)
                and len(set(value)) == len(value))
    if (state.get('schema_version') != 1 or state.get('binding') != binding or state.get('keys') != keys
            or not isinstance(state.get('sweep_id'), str) or not 0 < len(state['sweep_id']) <= 200
            or type(state.get('complete')) is not bool or not finite(state.get('started_at'))
            or not queue(state.get('capture_pending')) or not queue(state.get('validation_pending'))
            or 'pending' in state and not queue(state['pending'])):
        return False
    metadata, verified = state.get('cache'), state.get('verified_at')
    if (not isinstance(metadata, dict) or len(metadata) > len(keys)
            or not isinstance(verified, dict) or len(verified) > len(keys)):
        return False
    if any(key not in keys or not isinstance(meta, dict) or not digest(meta.get('sha256'))
           or not (meta.get('signature') == 'missing' or digest(meta.get('signature')))
           for key, meta in metadata.items()):
        return False
    if any(key not in keys or not finite(value) for key, value in verified.items()):
        return False
    if any(key in verified for key in [*state['capture_pending'], *state['validation_pending']]):
        return False
    return not state['complete'] or (not state['capture_pending'] and not state['validation_pending']
                                     and len(verified) == len(keys))


def _progress_paths(keys):
    directory = DIRECTORY / 'source-progress'
    return [directory / 'sweep.json', *(directory / f'source-{index:03d}.json' for index in range(len(keys)))]


def _progress_versions(root, keys, *, single_link=True):
    from flowmory import publication
    return {path: publication._file_version(root, path, single_link=single_link) for path in _progress_paths(keys)}


def _cache_candidate(request):
    """Fixed read-only worker: bounded cache bodies, one verified result per slot."""
    from flowmory import collection, publication
    root = Path(request['root'])
    keys, state, fresh = request['keys'], request['state'], request['fresh']
    if (not isinstance(keys, list) or len(keys) > 512 or len(set(keys)) != len(keys)
            or any(not isinstance(key, str) or len(key) != 64 or any(c not in '0123456789abcdef' for c in key) for key in keys)):
        return _unavailable('invalid_result')
    limit = min(request['cache_limit'], MAX_RESULT_BYTES)
    if type(limit) is not int or limit <= 0:
        return _unavailable('invalid_result')
    metadata = {key: dict(value) for key, value in state.get('cache', {}).items()}
    verified = dict(state.get('verified_at', {}))
    pending = list(state.get('capture_pending', keys))
    validation_pending = list(state.get('validation_pending', keys))
    slots = dict(zip(keys, _progress_paths(keys)[1:]))
    selected = [key for key in keys if key in metadata and (
        key not in pending or fresh.get(key, {}).get('status') == 'unchanged')]
    versions, total = {}, 0
    # Stat the entire selected set before opening any body. A per-slot limit is
    # not permission to read 512 individually valid 96 MiB cache files.
    for key in selected:
        version = publication._file_version(root, slots[key], single_link=True)
        # Scratch has no authority of its own. Over-budget slots lose their
        # cache proof and are recaptured fairly, without opening their bodies
        # or discarding other independently verifiable slots.
        if version is not None and total + version.size <= limit:
            versions[key] = version
            total += version.size
    def cached(key):
        before = versions.get(key)
        if before is None:
            return _unavailable('invalid_progress')
        value = _load(root / slots[key], before.size)
        meta = metadata.get(key, {})
        if (publication._file_version(root, slots[key], single_link=True) != before
                or value.get('signature') != meta.get('signature')
                or collection._digest(value) != meta.get('sha256')):
            return _unavailable('invalid_progress')
        return _validate_result(value, 'capture')
    results, failures, write_keys, completed = {}, {}, [], []
    used_bytes = used_files = output_bytes = 0
    max_bytes = min(request['limits']['MAX_TOTAL_BYTES'], collection.MAX_TOTAL_BYTES)
    max_files = min(request['limits']['MAX_FILES'], collection.MAX_FILES)
    for key in keys:
        if key in pending and key not in fresh:
            continue
        reused = key not in pending or fresh[key]['status'] == 'unchanged'
        result = cached(key) if reused else fresh[key]
        if result['status'] != 'unavailable':
            size = len(json.dumps(result, ensure_ascii=False).encode())
            if used_bytes + result['read_bytes'] > max_bytes or used_files + result['read_files'] > max_files:
                result = _unavailable('collection_coverage_limit_exceeded')
            elif output_bytes + size > limit:
                result = _unavailable('coverage_limit_exceeded')
            else:
                used_bytes += result['read_bytes']
                used_files += result['read_files']
                output_bytes += size
        if result['status'] == 'unavailable':
            failures[key] = result['reason']
            if result['reason'] == 'invalid_progress':
                metadata.pop(key, None)
            verified.pop(key, None)
            if key not in pending:
                pending.append(key)
            if key not in validation_pending:
                validation_pending.append(key)
            continue
        results[key] = result
        if not reused:
            metadata[key] = {'signature': result['signature'], 'sha256': collection._digest(result)}
            write_keys.append(key)
        if key in pending:
            completed.append(key)
            verified.pop(key, None)
            if key not in validation_pending:
                validation_pending.append(key)
    remaining = [key for key in pending if key not in completed]
    deferred = [key for key in remaining if failures.get(key) == 'batch_timeout']
    if 'collection_coverage_limit_exceeded' in failures.values():
        failures['collection'] = 'collection_coverage_limit_exceeded'
    return dict(status='available', results=results, metadata=metadata, verified=verified,
                pending=deferred + [key for key in remaining if key not in deferred],
                validation_pending=validation_pending, failures=failures, write_keys=write_keys)


def _stage_progress(root, keys, state, results, write_keys, deadline):
    """Serialize once outside the writer, then reuse checked data-inode staging."""
    from flowmory import publication
    slots = dict(zip(keys, _progress_paths(keys)[1:]))
    files, total = {}, 0
    for key in write_keys:
        if time.monotonic() >= deadline:
            raise TimeoutError('Cache preparation deadline exceeded')
        text = json.dumps(results[key], ensure_ascii=False, separators=(',', ':'))
        total += len(text.encode())
        if total > MAX_RESULT_BYTES:
            raise ValueError('Cache output coverage limit exceeded')
        files[slots[key]] = text
    progress = json.dumps(state, ensure_ascii=False, indent=2) + '\n'
    if len(progress.encode()) > MAX_PROGRESS_BYTES:
        raise ValueError('Cache progress metadata limit exceeded')
    files[_progress_paths(keys)[0]] = progress
    if time.monotonic() >= deadline:
        raise TimeoutError('Cache preparation deadline exceeded')
    batch = publication.prepare_data_files(root, files, owned_paths=set(files))
    if time.monotonic() >= deadline:
        publication.cleanup_data_files(root, batch)
        raise TimeoutError('Cache preparation deadline exceeded')
    return batch


def _retire_progress_stage(root, batch, versions):
    """Account for only this batch's checked two-name to one-name transition."""
    from flowmory import publication
    try:
        for entry in batch.files:
            retired = publication._retire_orphaned_link(root, entry.path, data_only=True)
            if retired is not None:
                path, before, after = retired
                if versions.get(path) != before:
                    return False
                versions[path] = after
        return True
    finally:
        publication.cleanup_data_files(root, batch)


def read_sources(root: Path, rows, *, binding: str, sweep_id: str,
                 source_timeout: float = SOURCE_TIMEOUT_SECONDS,
                 batch_timeout: float = BATCH_TIMEOUT_SECONDS, deadline: float | None = None,
                 before_validation: Callable[[dict], None] | None = None) -> dict:
    """Advance fair capture/verification with outside-writer cache preparation."""
    from flowmory import publication
    from flowmory.collection import _digest, MAX_FILE_BYTES, MAX_TOTAL_BYTES, MAX_FILES, IDENTIFIER
    from flowmory.runtime_lock import guard
    if (not math.isfinite(source_timeout) or source_timeout <= 0
            or not math.isfinite(batch_timeout) or batch_timeout < 0
            or deadline is not None and not math.isfinite(deadline)):
        raise ValueError('source and batch budgets must be finite and nonnegative')
    if not isinstance(binding, str) or len(binding) != 64 or any(c not in '0123456789abcdef' for c in binding):
        raise ValueError('invalid source authority binding')
    if not isinstance(sweep_id, str) or not IDENTIFIER.fullmatch(sweep_id):
        raise ValueError('invalid source sweep identity')
    rows = list(rows)
    if len(rows) > MAX_SOURCES:
        raise ValueError('source count exceeds coverage limit')
    deadline = min(time.monotonic()+batch_timeout, deadline) if deadline is not None else time.monotonic()+batch_timeout
    limits = {'MAX_FILE_BYTES': MAX_FILE_BYTES, 'MAX_TOTAL_BYTES': MAX_TOTAL_BYTES, 'MAX_FILES': MAX_FILES}
    by_key = {_digest(row): {'key': _digest(row), 'job': 'capture', 'root': str(root), 'row': row,
                           'limits': limits} for row in rows}
    keys = list(by_key)
    state_path = _progress_paths(keys)[0]
    def unavailable(reason):
        blocked = reason in {'authority_changed', 'coverage_limit_exceeded', 'collection_coverage_limit_exceeded', 'output_limit', 'source_error'}
        return dict(status='blocked' if blocked else 'pending', reason=reason, results={}, pending=keys,
                    failures={'preparation': reason}, phase='capturing', binding=binding,
                    coverage={'complete': False, 'total_sources': len(keys)}, sweep_id=sweep_id)
    # Recover only exact, owned post-commit hardlink pairs before binding inputs.
    # Unknown external aliases are rejected; body validation remains outside the writer.
    for path in _progress_paths(keys):
        publication._retire_orphaned_link(root, path, data_only=True)
    with guard(root):
        if source_binding(root) != binding:
            return unavailable('authority_changed')
        before = _progress_versions(root, keys)
        state = _load(root / state_path, MAX_PROGRESS_BYTES)
        if not _valid_sweep(state, keys, binding):
            # Old fixed slots remain inert scratch. New metadata never admits
            # their bodies merely because a filename or previous sweep exists.
            state = {'schema_version': 1, 'binding': binding, 'keys': keys, 'cache': {}}
        if state.get('sweep_id') != sweep_id:
            state.update(sweep_id=sweep_id, capture_pending=keys, validation_pending=keys,
                         verified_at={}, complete=False, started_at=time.time())
        elif state.get('complete'):
            state.update(validation_pending=keys, verified_at={}, complete=False)
        pending = list(state.get('capture_pending', keys))
        metadata = state.get('cache', {})
    requests = [{**by_key[key], 'expected_signature': metadata.get(key, {}).get('signature')} for key in pending]
    fresh = _read_many(requests, source_timeout=source_timeout, deadline=deadline)
    cache_deadline = time.monotonic() + CACHE_TIMEOUT_SECONDS
    request = dict(key='source-cache', job='source_cache', root=str(root), keys=keys,
                   state=state, fresh=fresh, limits=limits, cache_limit=MAX_RESULT_BYTES)
    # Empty/failed capture sets have no cache payload work and can preserve
    # their small fair queue directly; every body-bearing preparation is bounded
    # in the existing owned interpreter, independently of an expired read batch.
    has_bodies = (any(key not in pending for key in keys)
                  or any(value['status'] in {'available', 'unchanged'} for value in fresh.values()))
    prepared = (_read_many([request], source_timeout=CACHE_TIMEOUT_SECONDS, deadline=cache_deadline)['source-cache']
                if has_bodies else _cache_candidate(request))
    if prepared.get('status') == 'unavailable' and prepared.get('reason') == 'output_limit':
        # A compact old slot may fit at rest while its complete transport does
        # not. Invalidate scratch proofs instead of endlessly loading that old
        # set before ever observing a now-smaller native source again.
        prepared = dict(status='available', results={}, metadata={}, verified={}, pending=keys,
                        validation_pending=keys, failures={'preparation': 'output_limit'}, write_keys=[])
    elif prepared.get('status') != 'available':
        return unavailable(prepared.get('reason', 'invalid_result'))
    results, metadata, verified = prepared['results'], prepared['metadata'], prepared['verified']
    pending, validation_pending, failures = prepared['pending'], prepared['validation_pending'], prepared['failures']
    state.update(cache=metadata, capture_pending=pending, validation_pending=validation_pending,
                 verified_at=verified, complete=False, failures=failures,
                 phase='capturing' if pending else 'validating')
    batch = None
    try:
        batch = _stage_progress(root, keys, state, results, prepared['write_keys'], cache_deadline)
        with guard(root):
            if source_binding(root) != binding:
                return unavailable('authority_changed')
            if _progress_versions(root, keys) != before:
                return unavailable('progress_changed')
            publication.commit_data_files(root, batch)
            before = _progress_versions(root, keys, single_link=False)
        if not _retire_progress_stage(root, batch, before):
            return unavailable('progress_changed')
        batch = None
    except (OSError, ValueError, TimeoutError):
        return unavailable('cache_preparation_unavailable')
    finally:
        if batch is not None:
            publication.cleanup_data_files(root, batch)
    # Captured cache and its sweep are durable before signatures can time out.
    verification_keys = [key for key in validation_pending if key not in pending]
    if before_validation is not None:
        if pending:
            # All entries must belong to the same prepared candidate snapshot.
            verification_keys = []
        else:
            before_validation(results)
            # Slow compilation cannot spend the native signature budget.
            deadline = time.monotonic() + batch_timeout
    carried = [key for key in keys if key in verified]
    def signatures(selected, until):
        return _read_many([{**by_key[key], 'job': 'signature'} for key in selected],
                          source_timeout=source_timeout, deadline=until)

    validation = signatures(verification_keys, deadline)
    proof_round = set(verification_keys)
    if (carried and not pending and len(verification_keys) + len(carried) == len(keys)
            and all(validation[key].get('signature') == metadata[key]['signature'] for key in verification_keys)):
        # Earlier batches describe a different observation window. Revisit
        # them after the last outstanding batch has matched this candidate.
        # This pass has its own finite budget and never holds the writer.
        final_deadline = time.monotonic() + batch_timeout
        remaining_carried = carried
        while remaining_carried:
            rechecked = signatures(remaining_carried, final_deadline)
            validation.update(rechecked)
            deferred_carried = [key for key in remaining_carried
                                if rechecked[key].get('reason') == 'batch_timeout']
            if len(deferred_carried) == len(remaining_carried) or time.monotonic() >= final_deadline:
                break
            remaining_carried = deferred_carried
        proof_round.update(carried)
    checked, verification_failures = [], {}
    for key in keys:
        if key not in proof_round:
            continue
        value = validation[key]
        if value.get('status') == 'unavailable':
            verification_failures[key] = value.get('reason', 'read_error')
            verified.pop(key, None)
        elif value.get('signature') != metadata.get(key, {}).get('signature'):
            verification_failures[key] = 'source_changed'
            metadata.pop(key, None)
            verified.pop(key, None)
            pending.append(key)
            results.pop(key, None)
        else:
            checked.append(key)
            verified[key] = time.time()
    remaining = [key for key in dict.fromkeys([*validation_pending, *verification_failures]) if key not in checked]
    deferred = [key for key in remaining if verification_failures.get(key) == 'batch_timeout' or key in pending]
    validation_pending = deferred + [key for key in remaining if key not in deferred]
    failure_stages = {key: 'capture' for key in failures}
    failure_stages.update({key: 'signature' for key in verification_failures})
    failures.update(verification_failures)
    pending_all = list(dict.fromkeys([*pending, *validation_pending]))
    total = sum(result['read_bytes'] for result in results.values())
    count = sum(result['read_files'] for result in results.values())
    if total > MAX_TOTAL_BYTES or count > MAX_FILES:
        failures['collection'] = 'collection_coverage_limit_exceeded'
        failure_stages['collection'] = 'coverage'
    complete = not pending_all and not failures
    state.update(pending=pending_all, capture_pending=pending, validation_pending=validation_pending,
                 cache=metadata, verified_at=verified, failures=failures, complete=complete,
                 phase='prepared' if complete else 'capturing' if pending else 'validating')
    batch = None
    try:
        batch = _stage_progress(root, keys, state, {}, [], time.monotonic()+CACHE_TIMEOUT_SECONDS)
        with guard(root):
            if source_binding(root) != binding:
                return unavailable('authority_changed')
            if _progress_versions(root, keys) != before:
                return unavailable('progress_changed')
            publication.commit_data_files(root, batch)
    except (OSError, ValueError, TimeoutError):
        return unavailable('cache_preparation_unavailable')
    finally:
        if batch is not None:
            publication.cleanup_data_files(root, batch)
    blocked = any(reason in {'coverage_limit_exceeded', 'collection_coverage_limit_exceeded', 'output_limit', 'source_error'}
                  for reason in failures.values())
    rejected = {value['source']['id']: value['source']['reason'] for value in results.values()
                if value['source']['state'] == 'rejected'}
    return dict(status='blocked' if blocked else 'pending' if not complete else 'ready',
                **({'reason': SOURCE_DATALESS} if not blocked and SOURCE_DATALESS in failures.values() else {}),
                phase=state['phase'], sweep_id=sweep_id, binding=binding, results=results,
                pending=pending_all, failures=failures, rejected_sources=rejected,
                failure_stages=failure_stages, retryable=not blocked and not complete,
                operations=dict(captured_files=sum(value.get('read_files', 0) for value in fresh.values()),
                                captured_bytes=sum(value.get('read_bytes', 0) for value in fresh.values()),
                                cache_hits=sum(value['status'] == 'unchanged' for value in fresh.values()),
                                signature_jobs=sum(value.get('reason') != 'batch_timeout' for value in validation.values()),
                                scope='new_capture_payload_only; signature and cache I/O excluded'),
                coverage=dict(total_sources=len(keys), completed_sources=len(keys)-len(pending_all),
                              captured_sources=len(results)-len(rejected), verified_sources=len(verified),
                              rejected_sources=len(rejected), read_bytes=total, read_files=count,
                              complete=complete and not rejected),
                started_at=state.get('started_at'),
                validation_interval=dict(start=min(verified.values()) if verified else None,
                                         end=max(verified.values()) if verified else None),
                validated_at=max(verified.values()) if complete and verified else None)


def _execute_request(request):
    row = None
    try:
        from flowmory.collection import _capture_row, _discover
        root = Path(request['root'])
        if request['job'] == 'source_cache':
            return _cache_candidate(request)
        if request['job'] == 'federation_prepare':
            from flowmory.federation_prepare import worker_prepare
            return worker_prepare(request)
        if request['job'] == 'native_hash':
            return _native_hash(request)
        if request['job'] == 'discover':
            from flowmory import collection
            from flowmory.native_sources import ClaudeBindingPending

            collection._discovery_home = lambda _root: (Path(request['home']), request['isolated'])
            try:
                rows = _discover(root)
            except ClaudeBindingPending:
                return _unavailable('claude_binding_pending')
            if len(rows) > MAX_SOURCES:
                return {**_unavailable('source_count_exceeded'), 'source_count': len(rows)}
            return {'status': 'available', 'rows': rows}
        if request['job'] == 'canonical':
            from flowmory import collection
            collection._discovery_home = lambda _root: (Path(request['home']), request['isolated'])
            if request['selection'] is None:
                os.environ.pop('FLOWMORY_GLOBAL_PATH', None)
            else:
                os.environ['FLOWMORY_GLOBAL_PATH'] = request['selection']
            block = collection._canonical_block(root)
            return dict(status='available', authority=request['authority'], selection=request['selection'],
                        canonical=None if block is None else {
                            'text': block.text, 'sha256': hashlib.sha256(block.text.encode()).hexdigest()},
                        captured_at=time.time())
        from flowmory import collection
        for name, value in request.get('limits', {}).items():
            if name not in {'MAX_FILE_BYTES', 'MAX_TOTAL_BYTES', 'MAX_FILES'} or type(value) is not int or value <= 0:
                return _unavailable('invalid_result')
            # Internal callers may tighten a limit; workers never enlarge policy.
            setattr(collection, name, min(value, getattr(collection, name)))
        row = request['row']
        before = _source_signature(row, root=root)
        if request.get('expected_signature') == before:
            return {'status': 'unchanged', 'signature': before}
        if request['job'] == 'signature':
            return {'status': 'available', 'signature': before}
        if request['job'] != 'capture':
            return _unavailable('invalid_result')
        result = _capture_row(root, row, propagate_source_errors=True)
        after = _source_signature(row, root=root)
        if before != after:
            return _unavailable('source_changed')
        return dict(status='available', signature=after, **result)
    except SourceDatalessError:
        return _unavailable(SOURCE_DATALESS)
    except SourceRejectedError as exc:
        return _rejected_source(row, exc.path, exc.reason) if row is not None else _unavailable('source_error')
    except PermissionError as exc:
        if row is not None:
            rejected = Path(exc.filename) if exc.filename else Path(row['path'])
            return _rejected_source(row, rejected, 'permission_denied')
        return _unavailable('source_error' if request.get('job') == 'canonical' else 'read_error')
    except FileNotFoundError:
        return _unavailable('source_changed' if row is not None else
                            'source_error' if request.get('job') == 'canonical' else 'read_error')
    except OSError as exc:
        return _unavailable('source_error' if request.get('job') == 'canonical' or exc.errno in {errno.ELOOP, errno.ENOTDIR} else 'read_error')
    except ValueError as exc:
        message = str(exc).lower()
        return _unavailable('coverage_limit_exceeded' if 'limit' in message else
                            'source_changed' if 'changed' in message else 'source_error')
    except (KeyError, TypeError):
        return _unavailable('invalid_result')


def _worker() -> int:
    """Fixed read-only request vocabulary in an isolated Flowmory interpreter."""
    try:
        if os.name == 'posix':
            try:
                # Yield CPU in this owned child only; never raise an inherited
                # low priority. Sandboxes may deny this optional scheduling hint.
                os.setpriority(os.PRIO_PROCESS, 0, max(10, os.getpriority(os.PRIO_PROCESS, 0)))
            except OSError:
                pass
        request = json.load(sys.stdin)
        if os.name == 'posix':
            import resource
            resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_RESULT_BYTES, MAX_RESULT_BYTES))
        from flowmory.collection import MAX_TOTAL_BYTES, MAX_FILES
        used_bytes = used_files = 0
        for item in request['requests']:
            print(json.dumps({'started': item['key']}), flush=True)
            value = _execute_request(item)
            if item['job'] == 'capture' and value.get('status') == 'available':
                used_bytes += value['read_bytes']
                used_files += value['read_files']
                if used_bytes > MAX_TOTAL_BYTES or used_files > MAX_FILES:
                    value = _unavailable('collection_coverage_limit_exceeded')
            print(json.dumps({'key': item['key'], 'result': value}, ensure_ascii=False), flush=True)
        return 0
    except (KeyError, OSError, TypeError, ValueError):
        return 2


if __name__ == '__main__':
    raise SystemExit(_worker())
