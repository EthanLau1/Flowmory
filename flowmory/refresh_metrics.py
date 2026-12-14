"""Producer-only bounded work journal; readers never infer unobserved uptime.

The eight UTC day slots are local operational measurements, not portable memory.
Refresh calls and observer bookkeeping count as work. Separate heartbeats describe
finite service observation intervals. CPU excludes all child workers; clock
jumps, missing heartbeats and unfinished calls never become complete work data.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
from collections import OrderedDict
from threading import Lock
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as tz
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from flowmory.publication import _directory
from flowmory.runtime_lock import guard, measure_lock_wait

DIRECTORY = Path('state/refresh-metrics')
MAX_BYTES = 16 * 1024 * 1024
SLOTS = 8
CLOCK_EPOCH = uuid4().hex  # process epoch: monotonic values are never compared across epochs
_monotonic = time.monotonic
_process_time = time.process_time
_status_now = time.time
MAX_HEARTBEAT_GAP_SECONDS = 300
MAX_HEADER_BYTES = 128
MAX_HEADER_RECOVERY_ENTRIES = 128
_ID = re.compile(r'[A-Za-z0-9_-]{1,200}\Z')
MAX_CACHED_SLOTS = 16
MAX_CACHED_IDENTITIES = 32768
_APPEND_CACHE = OrderedDict()
_CACHE_LOCK = Lock()


def _utc_now() -> str:
    return datetime.now(tz.utc).isoformat()


def _instant(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('Measurement timestamps require a timezone')
    return result.astimezone(tz.utc)


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError('Measurement numbers must be finite and nonnegative')
    return float(value)


def _validate(receipt: dict) -> dict:
    # Whitelist operational fields: never persist an exception, prompt or source text.
    if not isinstance(receipt, dict):
        raise ValueError('Invalid measurement record')
    result = {key: receipt[key] for key in ('attempt_id', 'clock_epoch', 'started_at',
               'start_monotonic', 'finished_at', 'end_monotonic', 'status', 'cpu_ms',
               'lock_wait_ms', 'stages', 'sweep_id', 'files', 'directories', 'bytes',
               'cache_hits', 'pending_sources', 'release_id', 'measurement_error', 'kind') if key in receipt}
    result.setdefault('kind', 'refresh')
    if result['kind'] not in {'refresh', 'observation'}:
        raise ValueError('Invalid automatic work kind')
    for key in ('attempt_id', 'clock_epoch'):
        if not isinstance(result.get(key), str) or not _ID.fullmatch(result[key]):
            raise ValueError('Invalid measurement identity')
    _instant(result['started_at'])
    _number(result['start_monotonic'])
    if result.get('status') not in {'running', 'ok', 'pending', 'blocked', 'error', 'busy'}:
        raise ValueError('Invalid measurement status')
    if result['status'] != 'running':
        _instant(result['finished_at'])
        if _number(result['end_monotonic']) < result['start_monotonic']:
            raise ValueError('Monotonic measurement regressed')
        _number(result['cpu_ms'])
    for key in ('lock_wait_ms', 'files', 'directories', 'bytes', 'cache_hits', 'pending_sources'):
        if result.get(key) is not None:
            _number(result[key])
    stages = result.get('stages', {})
    if not isinstance(stages, dict) or len(stages) > 32:
        raise ValueError('Invalid measurement stages')
    for key, value in stages.items():
        if not isinstance(key, str) or not _ID.fullmatch(key):
            raise ValueError('Invalid measurement stage')
        _number(value)
    for key in ('sweep_id', 'release_id'):
        if result.get(key) is not None and (not isinstance(result[key], str) or not _ID.fullmatch(result[key])):
            raise ValueError('Invalid measurement release')
    if 'measurement_error' in result and not isinstance(result['measurement_error'], bool):
        raise ValueError('Invalid measurement error flag')
    return result


def _signature(info) -> tuple:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_nlink, info.st_mode)


def _journal_info(descriptor: int, *, enforce_size: bool = True):
    info = os.fstat(descriptor)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or enforce_size and info.st_size > MAX_BYTES):
        raise ValueError('Invalid measurement journal')
    return info


def _header_day(first: bytes) -> str:
    header = json.loads(first)
    if not isinstance(header, dict) or set(header) != {'utc_day'}:
        raise ValueError('Invalid measurement journal header')
    day = header['utc_day']
    if not isinstance(day, str) or datetime.fromisoformat(day).date().isoformat() != day:
        raise ValueError('Invalid measurement journal day')
    return day


def _read_header(descriptor: int) -> str:
    """Only a bounded valid header can establish an expired slot's age."""
    before = _signature(_journal_info(descriptor, enforce_size=False))
    first, separator, _ = os.pread(descriptor, MAX_HEADER_BYTES, 0).partition(b'\n')
    if not separator:
        raise ValueError('Invalid measurement journal header')
    day = _header_day(first)
    if _signature(_journal_info(descriptor, enforce_size=False)) != before:
        raise ValueError('Measurement journal changed during header read')
    return day


def _read_journal(descriptor: int) -> list[dict]:
    """Always read the actual bounded body; also used by uncached readers."""
    before = _journal_info(descriptor)
    body = os.pread(descriptor, MAX_BYTES + 1, 0)
    if (len(body) != before.st_size or len(body) > MAX_BYTES or not body.endswith(b'\n')
            or _signature(_journal_info(descriptor)) != _signature(before)):
        raise ValueError('Measurement journal changed or is truncated')
    rows = [json.loads(line) for line in body.splitlines()]
    if not rows or not isinstance(rows[0], dict) or set(rows[0]) != {'utc_day'}:
        raise ValueError('Invalid measurement journal header')
    if datetime.fromisoformat(rows[0]['utc_day']).date().isoformat() != rows[0]['utc_day']:
        raise ValueError('Invalid measurement journal day')
    return rows


def _read_slot(root: Path, name: str) -> list[dict]:
    try:
        directory = _directory(root, DIRECTORY)
    except FileNotFoundError:
        return []
    try:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return []
        try:
            rows = _read_journal(descriptor)
            _verified_index(rows, observer=name.startswith('observer-'), enforce_limit=False)
            return rows
        finally:
            os.close(descriptor)
    finally:
        os.close(directory)


def _forget(key) -> None:
    with _CACHE_LOCK:
        _APPEND_CACHE.pop(key, None)


def _cached(key, signature):
    with _CACHE_LOCK:
        entry = _APPEND_CACHE.get(key)
        if entry is not None and entry['signature'] == signature:
            _APPEND_CACHE.move_to_end(key)
            return entry
        _APPEND_CACHE.pop(key, None)
    return None


def _remember(key, entry) -> None:
    with _CACHE_LOCK:
        _APPEND_CACHE.pop(key, None)
        while _APPEND_CACHE and (len(_APPEND_CACHE) >= MAX_CACHED_SLOTS
                or sum(len(item['index']) for item in _APPEND_CACHE.values())
                   + len(entry['index']) > MAX_CACHED_IDENTITIES):
            _APPEND_CACHE.popitem(last=False)
        if MAX_CACHED_SLOTS > 0 and len(entry['index']) <= MAX_CACHED_IDENTITIES:
            _APPEND_CACHE[key] = entry


def _digest(row: dict) -> bytes:
    # Python receipt equality treats 1 and 1.0 as equal. Preserve that existing
    # idempotence contract without retaining complete rows or their stage maps.
    def normalized(value):
        if isinstance(value, dict):
            return {key: normalized(item) for key, item in value.items()}
        return int(value) if isinstance(value, float) and value.is_integer() else value
    return hashlib.sha256(json.dumps(normalized(row), sort_keys=True,
                                    allow_nan=False, separators=(',', ':')).encode()).digest()


def _index_value(row: dict, observer: bool):
    if observer:
        return (row['observer_id'], row['sequence']), (_digest(row),)
    return row['attempt_id'], (_digest(row), row['status'], row['clock_epoch'],
                              row['started_at'], row['start_monotonic'])


def _check_identity(index: dict, identity, value, observer: bool, *, enforce_limit: bool = True) -> bool:
    existing = index.get(identity)
    if existing is not None:
        if existing == value:
            return False
        if observer or existing[1] != 'running' or existing[2:] != value[2:]:
            raise ValueError('Measurement identity cannot be rewritten')
    elif enforce_limit and len(index) >= MAX_CACHED_IDENTITIES:
        raise ValueError('Measurement journal identity capacity reached')
    return True


def _verified_index(rows: list[dict], *, observer: bool, enforce_limit: bool = True) -> dict:
    index = {}
    timestamp = 'observed_at' if observer else 'started_at'
    for item in rows[1:]:
        item = _validate_observation(item) if observer else _validate(item)
        if _instant(item[timestamp]).date().isoformat() != rows[0]['utc_day']:
            raise ValueError('Measurement journal day mismatch')
        identity, value = _index_value(item, observer)
        if _check_identity(index, identity, value, observer, enforce_limit=enforce_limit):
            index[identity] = value
    return index


def _named_signature(directory: int, name: str) -> tuple:
    return _signature(os.stat(name, dir_fd=directory, follow_symlinks=False))


def _recover_header_link(directory: int, name: str, descriptor: int, date: str) -> None:
    """Retire only the exact two-name residue of no-clobber initialization."""
    initial = os.fstat(descriptor)
    if initial.st_nlink == 1:
        return
    if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 2 or initial.st_size > MAX_HEADER_BYTES:
        raise ValueError('Invalid measurement header link')
    signature = _signature(initial)
    prefix = '.metrics-header-' + name + '-'
    pattern = re.compile(re.escape(prefix) + r'[0-9a-f]{32}\.tmp\Z')
    matches = []
    with os.scandir(directory) as entries:
        for index, candidate in enumerate(entries):
            if index >= MAX_HEADER_RECOVERY_ENTRIES:
                raise ValueError('Measurement header recovery directory capacity reached')
            if not candidate.name.startswith(prefix):
                continue
            info = candidate.stat(follow_symlinks=False)
            if not pattern.fullmatch(candidate.name) or not stat.S_ISREG(info.st_mode):
                raise ValueError('Unsafe measurement header recovery stage')
            if (info.st_dev, info.st_ino) == (initial.st_dev, initial.st_ino):
                if _signature(info) != signature:
                    raise ValueError('Measurement header recovery stage changed')
                matches.append(candidate.name)
    if len(matches) != 1:
        raise ValueError('Measurement header link has no unique owned partner')
    raw = os.pread(descriptor, MAX_HEADER_BYTES, 0)
    if len(raw) != initial.st_size:
        raise ValueError('Incomplete measurement initialization header')
    first, separator, remainder = raw.partition(b'\n')
    if not separator or remainder:
        raise ValueError('Incomplete measurement initialization header')
    day = _header_day(first)
    if (day > date or datetime.fromisoformat(day).date().toordinal() % SLOTS
            != datetime.fromisoformat(date).date().toordinal() % SLOTS):
        raise ValueError('Measurement initialization header belongs to another day')
    if (_signature(os.fstat(descriptor)) != signature
            or _named_signature(directory, name) != signature
            or _named_signature(directory, matches[0]) != signature):
        raise ValueError('Measurement header link changed before retirement')
    os.unlink(matches[0], dir_fd=directory)
    os.fsync(directory)
    current = _signature(_journal_info(descriptor, enforce_size=False))
    if current[:4] + current[6:] != signature[:4] + signature[6:] or _named_signature(directory, name) != current:
        raise ValueError('Measurement header changed during link retirement')


def _write_header(directory: int, name: str, header: bytes, *,
                  descriptor: int | None = None, signature: tuple | None = None) -> None:
    """Create without clobbering, or replace one proven expired slot atomically."""
    temporary = '.metrics-header-' + name + '-' + uuid4().hex + '.tmp'
    output = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
    try:
        written = 0
        while written < len(header):
            count = os.write(output, header[written:])
            if count <= 0:
                raise OSError('Incomplete measurement header write')
            written += count
        os.fsync(output)
        staged = _signature(_journal_info(output))
        if staged[2] != len(header) or _named_signature(directory, temporary) != staged:
            raise ValueError('Measurement rotation stage changed')
        if descriptor is None:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        else:
            if (_signature(_journal_info(descriptor, enforce_size=False)) != signature
                    or _named_signature(directory, name) != signature):
                raise ValueError('Measurement journal changed before rotation')
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            current = os.fstat(output)
            try:
                named = os.stat(temporary, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                named = None
            if (named is not None and stat.S_ISREG(named.st_mode)
                    and _signature(current) == _signature(named)):
                owned = current.st_nlink == 1
                if current.st_nlink == 2:
                    try:
                        owned = _named_signature(directory, name) == _signature(current)
                    except FileNotFoundError:
                        pass
                if owned:
                    os.unlink(temporary, dir_fd=directory)
                    os.fsync(directory)
        finally:
            os.close(output)


def _append_row(root: Path, row: dict, *, observer: bool) -> None:
    timestamp = 'observed_at' if observer else 'started_at'
    date = _instant(row[timestamp]).date().isoformat()
    prefix = 'observer-day' if observer else 'day'
    name = f'{prefix}-{datetime.fromisoformat(date).date().toordinal() % SLOTS}.jsonl'
    key = (str(root), name)
    encoded = (json.dumps(row, sort_keys=True, allow_nan=False) + '\n').encode()
    header = (json.dumps({'utc_day': date}) + '\n').encode()
    if len(header) + len(encoded) > MAX_BYTES:
        raise ValueError('Measurement journal capacity reached')
    identity, value = _index_value(row, observer)
    with guard(root):
        directory = _directory(root, DIRECTORY, create=True)
        descriptor = None
        try:
            for _ in range(2):  # at most one replacement of an expired slot
                try:
                    descriptor = os.open(name, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                                         dir_fd=directory)
                except FileNotFoundError:
                    _forget(key)
                    _write_header(directory, name, header)
                    descriptor = os.open(name, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                                         dir_fd=directory)
                _recover_header_link(directory, name, descriptor, date)
                signature = _signature(_journal_info(descriptor, enforce_size=False))
                if _named_signature(directory, name) != signature:
                    raise ValueError('Measurement journal was replaced')
                entry = _cached(key, signature)
                if entry is None or entry['date'] != date:
                    old_date = _read_header(descriptor)
                    old_ordinal = datetime.fromisoformat(old_date).date().toordinal()
                    target_ordinal = datetime.fromisoformat(date).date().toordinal()
                    if old_ordinal % SLOTS != target_ordinal % SLOTS:
                        raise ValueError('Measurement journal header does not belong to its slot')
                    if (_signature(_journal_info(descriptor, enforce_size=False)) != signature
                            or _named_signature(directory, name) != signature):
                        raise ValueError('Measurement journal changed before rotation')
                    if old_date > date:
                        raise ValueError('Expired measurement cannot overwrite a newer day')
                    if target_ordinal - old_ordinal >= SLOTS:
                        _forget(key)
                        _write_header(directory, name, header, descriptor=descriptor, signature=signature)
                        os.close(descriptor)
                        descriptor = None
                        continue
                if entry is None:
                    rows = _read_journal(descriptor)
                    index = _verified_index(rows, observer=observer)
                    if (_signature(_journal_info(descriptor)) != signature
                            or _named_signature(directory, name) != signature):
                        raise ValueError('Measurement journal changed during validation')
                    entry = dict(signature=signature, date=rows[0]['utc_day'], index=index)
                if entry['date'] == date:
                    break
                if entry['date'] > date:
                    raise ValueError('Expired measurement cannot overwrite a newer day')
                _forget(key)
                _write_header(directory, name, header, descriptor=descriptor, signature=signature)
                os.close(descriptor)
                descriptor = None
            else:
                raise ValueError('Measurement journal rotation failed')
            if not _check_identity(entry['index'], identity, value, observer):
                if (_signature(_journal_info(descriptor)) != signature
                        or _named_signature(directory, name) != signature):
                    raise ValueError('Measurement journal changed before identity check')
                _remember(key, entry)
                return
            size = signature[2]
            if size + len(encoded) > MAX_BYTES:
                raise ValueError('Measurement journal capacity reached')
            if (_signature(_journal_info(descriptor)) != signature
                    or _named_signature(directory, name) != signature):
                raise ValueError('Measurement journal changed before append')
            # An index is trusted again only after the actual append is durable.
            _forget(key)
            written = 0
            snapshot = None
            try:
                while written < len(encoded):
                    count = os.write(descriptor, encoded[written:])
                    if count <= 0:
                        raise OSError('Incomplete measurement append')
                    written += count
                snapshot = _signature(_journal_info(descriptor))
                if (snapshot[2] != size + len(encoded) or snapshot[:2] != signature[:2]
                        or snapshot[5:] != signature[5:]):
                    snapshot = None
                    raise ValueError('Measurement journal changed during append')
                os.fsync(descriptor)
                if (_signature(_journal_info(descriptor)) != snapshot
                        or _named_signature(directory, name) != snapshot):
                    raise ValueError('Measurement journal changed after append')
            except BaseException:
                # A failed final fsync must not certify a heartbeat endpoint.
                # Roll back only our full append while the owned descriptor
                # and path still match its exact post-write snapshot.
                if snapshot is not None:
                    try:
                        if (_signature(_journal_info(descriptor)) == snapshot
                                and _named_signature(directory, name) == snapshot):
                            os.ftruncate(descriptor, size)
                            os.fsync(descriptor)
                    except (OSError, ValueError):
                        pass
                raise
            entry['index'][identity] = value
            entry['signature'] = snapshot
            _remember(key, entry)
        except BaseException:
            _forget(key)
            raise
        finally:
            if descriptor is not None:
                os.close(descriptor)
            os.close(directory)


def record_attempt(root: Path, receipt: dict) -> None:
    """Idempotently append a producer receipt, rejecting changed identities."""
    root, _ = _observer_root(root)
    _append_row(root, _validate(receipt), observer=False)


def start_attempt(*, kind: str = 'refresh') -> dict:
    """Capture clocks in memory before runtime preflight; perform no I/O."""
    if kind not in {'refresh', 'observation'}:
        raise ValueError('Invalid automatic work kind')
    return dict(attempt_id=uuid4().hex, clock_epoch=CLOCK_EPOCH, started_at=_utc_now(),
                start_monotonic=_monotonic(), status='running', lock_wait_ms=None,
                stages={}, kind=kind, _cpu_started=_process_time())


@contextmanager
def measure_attempt(root: Path, *, started: dict | None = None, kind: str = 'refresh'):
    """Persist only after preflight. Journal failures never prevent refresh."""
    if kind not in {'refresh', 'observation'}:
        raise ValueError('Invalid automatic work kind')
    receipt = dict(started) if started is not None else start_attempt(kind=kind)
    receipt.setdefault('kind', kind)
    cpu = receipt.pop('_cpu_started')
    with measure_lock_wait() as waits:
        try:
            record_attempt(root, receipt)
        except (OSError, ValueError, TimeoutError):
            receipt['measurement_error'] = True
        try:
            yield receipt
        except BaseException:
            receipt['status'] = 'error'
            raise
        finally:
            if receipt['status'] == 'running':
                receipt['status'] = 'ok'
            receipt.update(finished_at=_utc_now(), end_monotonic=_monotonic(),
                           cpu_ms=max(0, _process_time() - cpu) * 1000,
                           lock_wait_ms=waits['lock_wait_ms'])
            try:
                record_attempt(root, receipt)
            except (OSError, ValueError, TimeoutError):
                receipt['measurement_error'] = True


def _observer_root(root: Path) -> tuple[Path, str]:
    from flowmory.harvest import canonical_data_root
    from flowmory.collection import validate_runtime_root
    from flowmory.user_scope import ensure_user_scope
    root = canonical_data_root(Path(root))
    validate_runtime_root(root)
    return root, ensure_user_scope(root, create=False)


def _validate_observation(row: dict) -> dict:
    keys = {'observer_id', 'clock_epoch', 'sequence', 'event', 'previous_at',
            'observed_at', 'previous_monotonic', 'monotonic',
            'heartbeat_max_gap_seconds', 'measurement_ok'}
    if not isinstance(row, dict) or set(row) != keys:
        raise ValueError('Invalid observer record')
    for key in ('observer_id', 'clock_epoch'):
        if not isinstance(row[key], str) or not _ID.fullmatch(row[key]):
            raise ValueError('Invalid observer identity')
    if type(row['sequence']) is not int or row['sequence'] < 0:
        raise ValueError('Invalid observer sequence')
    if row['event'] not in {'start', 'heartbeat', 'stop'} or not isinstance(row['measurement_ok'], bool):
        raise ValueError('Invalid observer event')
    _instant(row['previous_at'])
    _instant(row['observed_at'])
    for key in ('previous_monotonic', 'monotonic'):
        _number(row[key])
    gap = _number(row['heartbeat_max_gap_seconds'])
    if not 1 <= gap <= MAX_HEARTBEAT_GAP_SECONDS:
        raise ValueError('Invalid heartbeat bound')
    if row['event'] == 'start' and (row['sequence'] != 0
            or row['previous_at'] != row['observed_at']
            or row['previous_monotonic'] != row['monotonic']):
        raise ValueError('Invalid observer start')
    if row['event'] != 'start' and row['sequence'] == 0:
        raise ValueError('Invalid observer sequence')
    return dict(row)


def _record_observation(root: Path, row: dict) -> None:
    _append_row(root, _validate_observation(row), observer=True)


def start_observer(root: Path, *, heartbeat_max_gap_seconds: float = 120) -> dict:
    """Start producer observation; heartbeats certify bounded elapsed segments.

    Call before/after refresh and after each poll sleep. The returned mutable
    token belongs to this runtime, owner and process clock epoch. I/O failures
    propagate so the producer can report unavailable telemetry; no liveness is
    inferred from a file's existence or from a promised future heartbeat.
    """
    started = start_attempt(kind='observation')
    wall, mono = started['started_at'], started['start_monotonic']
    row = dict(observer_id=uuid4().hex, clock_epoch=CLOCK_EPOCH, sequence=0,
               event='start', previous_at=wall, observed_at=wall,
               previous_monotonic=mono, monotonic=mono,
               heartbeat_max_gap_seconds=heartbeat_max_gap_seconds, measurement_ok=True)
    _validate_observation(row)
    root, owner = _observer_root(root)
    with measure_attempt(root, started=started) as work:
        _record_observation(root, row)
    return dict(row, _root=str(root), _owner=owner,
                _measurement_error=bool(work.get('measurement_error')))


def _advance_observer(root: Path, token: dict, event: str, measurement_ok: bool) -> dict:
    started = start_attempt(kind='observation')
    wall, mono = started['started_at'], started['start_monotonic']
    root, owner = _observer_root(root)
    if (token.get('_root') != str(root) or token.get('_owner') != owner
            or token.get('clock_epoch') != CLOCK_EPOCH or token.get('event') == 'stop'):
        raise ValueError('Observer token belongs to another runtime, owner or process clock')
    row = {key: value for key, value in token.items() if not key.startswith('_')}
    _validate_observation(row)
    row.update(sequence=row['sequence'] + 1, event=event,
               previous_at=row['observed_at'], previous_monotonic=row['monotonic'],
               observed_at=wall, monotonic=mono,
               measurement_ok=measurement_ok and not token.get('_measurement_error', False))
    work = {}
    try:
        with measure_attempt(root, started=started) as work:
            _record_observation(root, row)
            token.update(row)
            token['_measurement_error'] = False
    finally:
        if work.get('measurement_error'):
            token['_measurement_error'] = True
    return token


def heartbeat_observer(root: Path, token: dict, *, measurement_ok: bool = True) -> dict:
    """Persist a heartbeat, retaining clock/gap/measurement uncertainty forever in its slot."""
    return _advance_observer(root, token, 'heartbeat', measurement_ok)


def stop_observer(root: Path, token: dict, *, measurement_ok: bool = True) -> dict:
    """Close observation at the actual stop clock; never extrapolate to midnight."""
    return _advance_observer(root, token, 'stop', measurement_ok)


def _merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _render_intervals(intervals: list[tuple[float, float]]) -> list[dict]:
    return [dict(start=datetime.fromtimestamp(a, tz.utc).isoformat(),
                 end=datetime.fromtimestamp(b, tz.utc).isoformat()) for a, b in intervals]


def _service_status(root: Path, start: float, end: float, now: float) -> dict:
    window_end = max(start, min(end, now))
    rows, corrupt = {}, False
    for slot in range(SLOTS):
        try:
            for row in _read_slot(root, f'observer-day-{slot}.jsonl')[1:]:
                row = _validate_observation(row)
                key = (row['observer_id'], row['sequence'])
                if key in rows and rows[key] != row:
                    raise ValueError('Conflicting observer identity')
                rows[key] = row
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            corrupt = True
    # Retention may omit an observer's old prefix. Within retained evidence,
    # however, a missing/conflicting event must not silently erase a known bad
    # measurement or let a later heartbeat bridge it.
    previous_by_observer = {}
    for row in sorted(rows.values(), key=lambda item: (item['observer_id'], item['sequence'])):
        previous = previous_by_observer.get(row['observer_id'])
        if previous is not None and (
                row['sequence'] != previous['sequence'] + 1
                or row['clock_epoch'] != previous['clock_epoch']
                or row['previous_at'] != previous['observed_at']
                or row['previous_monotonic'] != previous['monotonic']
                or row['heartbeat_max_gap_seconds'] != previous['heartbeat_max_gap_seconds']
                or previous['event'] == 'stop'):
            corrupt = True
        previous_by_observer[row['observer_id']] = row
    intervals, last, uncertain, measurement_errors, relevant = [], {}, 0, 0, False
    for row in rows.values():
        a = _instant(row['previous_at']).timestamp()
        b = _instant(row['observed_at']).timestamp()
        elapsed = row['monotonic'] - row['previous_monotonic']
        implied_end = a + max(0, elapsed)
        point_relevant = start <= b < end and b <= window_end
        if row['event'] == 'start':
            relevant |= point_relevant
        else:
            touches = max(min(a, b), start) < min(max(a, b, implied_end), window_end)
            if point_relevant:
                relevant = True
            if touches or point_relevant:
                measurement_errors += not row['measurement_ok']
                relevant = True
                if elapsed < 0 or elapsed > row['heartbeat_max_gap_seconds'] or abs(b - implied_end) > 1:
                    uncertain += 1
                elif touches and min(b, window_end) > max(a, start):
                    intervals.append((max(a, start), min(b, window_end)))
        previous = last.get(row['observer_id'])
        if previous is None or row['sequence'] > previous['sequence']:
            last[row['observer_id']] = row
    merged = _merge(intervals)
    missing, cursor = [], start
    for a, b in merged:
        if a > cursor:
            missing.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < window_end:
        missing.append((cursor, window_end))
    complete = (now >= end and merged == [(start, end)] and not uncertain and not corrupt)
    return dict(service_coverage='complete' if complete else 'partial' if relevant or corrupt else 'unavailable',
                service_observed_minutes=sum(b - a for a, b in merged) / 60 if relevant else None,
                service_missing_minutes=sum(b - a for a, b in missing) / 60,
                service_unelapsed_minutes=(end - window_end) / 60,
                service_observation_intervals=_render_intervals(merged),
                service_missing_intervals=_render_intervals(missing),
                service_observation_window=_render_intervals([(start, window_end)])[0],
                service_uncertain_intervals=uncertain, measurement_error_intervals=measurement_errors,
                open_observers=sum(row['event'] != 'stop' and start <= _instant(row['observed_at']).timestamp() < window_end
                                   for row in last.values()),
                service_journal_error=corrupt)


def _journal_generation(root: Path):
    """Fence fixed journal slots without reading bodies, caching, or locking."""
    try:
        directory = _directory(root, DIRECTORY)
    except FileNotFoundError:
        return None
    try:
        slots = []
        for prefix in ('day', 'observer-day'):
            for slot in range(SLOTS):
                try:
                    slots.append(_named_signature(directory, f'{prefix}-{slot}.jsonl'))
                except FileNotFoundError:
                    slots.append(None)
        return _signature(os.fstat(directory)), tuple(slots)
    finally:
        os.close(directory)


def daily_status(root: Path, *, day: str | None = None, timezone: str = 'Asia/Shanghai') -> dict:
    """Read bounded evidence without creating files, locks, or a success receipt."""
    from flowmory.harvest import canonical_data_root
    root = canonical_data_root(Path(root))
    zone = ZoneInfo(timezone)
    now = _status_now()
    date = datetime.fromisoformat(day).date() if day else datetime.fromtimestamp(now, zone).date()
    start = datetime.combine(date, datetime.min.time(), zone).timestamp()
    end = datetime.combine(date + timedelta(days=1), datetime.min.time(), zone).timestamp()
    generation, stat_error = None, False
    try:
        generation = _journal_generation(root)
    except (OSError, ValueError):
        stat_error = True
    latest = {}
    corrupt = False
    for slot in range(SLOTS):
        try:
            rows = _read_slot(root, f'day-{slot}.jsonl')
            for row in rows[1:]:
                value = _validate(row)
                latest[value['attempt_id']] = value
        except (OSError, ValueError, TypeError, KeyError):
            corrupt = True
    intervals, cpu, incomplete, uncertain = [], 0., 0, 0
    kinds = {kind: dict(count=0, failed=0, incomplete=0, uncertain=0, errors=0,
                       intervals=[], relevant=[]) for kind in ('refresh', 'observation')}
    cpu_intervals = {}
    cpu_overlap = False
    relevant, wait_ms, measurement_errors = [], 0., 0
    for row in latest.values():
        category = kinds[row['kind']]
        left = _instant(row['started_at']).timestamp()
        if row['status'] == 'running':
            # An unclosed attempt may span the next day. Never invent its end.
            if left < end:
                incomplete += 1
                category['incomplete'] += 1
            continue
        wall_end = _instant(row['finished_at']).timestamp()
        elapsed = row['end_monotonic'] - row['start_monotonic']
        right = left + elapsed
        if (max(left, start) >= min(max(right, wall_end), end)
                and not (left == max(right, wall_end) and start <= left < end)):
            continue
        category['count'] += 1
        category['relevant'].append(row)
        relevant.append(row)
        measurement_errors += bool(row.get('measurement_error'))
        category['errors'] += bool(row.get('measurement_error'))
        category['failed'] += row['status'] in {'error', 'blocked', 'busy'}
        if abs(wall_end - right) > 1 or elapsed == 0 and row['cpu_ms'] > 0:
            uncertain += 1
            category['uncertain'] += 1
            continue
        a, b = max(left, start), min(right, end)
        if b > a:
            intervals.append((a, b))
            category['intervals'].append((a, b))
            # process_time deltas from concurrent callers share the same CPU
            # counter. Their overlapping portions cannot safely be summed.
            epoch_intervals = cpu_intervals.setdefault(row['clock_epoch'], [])
            epoch_intervals.append((a, b))
            cpu += row['cpu_ms'] / 1000 * (b - a) / elapsed
            if row.get('lock_wait_ms') is not None:
                wait_ms += row['lock_wait_ms'] * (b - a) / elapsed
    for epoch_intervals in cpu_intervals.values():
        previous_end = None
        for a, b in sorted(epoch_intervals):
            if previous_end is not None and a < previous_end:
                cpu_overlap = True
                break
            previous_end = b
    merged = _merge(intervals)
    refresh = kinds['refresh']
    bookkeeping = kinds['observation']
    refresh_intervals = _merge(refresh['intervals'])
    bookkeeping_intervals = _merge(bookkeeping['intervals'])
    last = max(refresh['relevant'], key=lambda row: row['started_at'], default={})
    last_bookkeeping = max(bookkeeping['relevant'], key=lambda row: row['started_at'], default={})
    service = _service_status(root, start, end, now)
    ending = None
    try:
        ending = _journal_generation(root)
    except (OSError, ValueError):
        stat_error = True
    # No single-file read can certify that the attempt and service families
    # came from one stable generation. A missing directory at both ends also
    # cannot certify evidence read from a transient directory in between.
    transient = generation is None and ending is None and (
        bool(latest) or corrupt or service['service_coverage'] != 'unavailable')
    snapshot_consistent = not stat_error and generation == ending and not transient
    snapshot_reason = ('journal_stat_error' if stat_error else
                       'journal_changed_during_read' if not snapshot_consistent else None)
    if not snapshot_consistent:
        service['service_coverage'] = 'partial'
    corrupt |= service['service_journal_error']
    complete = (snapshot_consistent and service['service_coverage'] == 'complete' and not incomplete and not uncertain
                and not corrupt and not cpu_overlap and not measurement_errors
                and not service['measurement_error_intervals'])
    available = (bool(relevant) or incomplete or corrupt or service['service_coverage'] != 'unavailable')
    return dict(day=date.isoformat(), timezone=timezone,
                coverage='complete' if complete else 'partial' if available else 'unavailable',
                snapshot_consistent=snapshot_consistent, snapshot_reason=snapshot_reason,
                coverage_basis='attempt_receipts_and_bounded_observer_heartbeats; no extrapolation beyond durable endpoints',
                busy_minutes=sum(b - a for a, b in merged) / 60 if merged else 0. if complete else None,
                refresh_busy_minutes=sum(b - a for a, b in refresh_intervals) / 60 if refresh_intervals else 0. if complete else None,
                bookkeeping_busy_minutes=sum(b - a for a, b in bookkeeping_intervals) / 60 if bookkeeping_intervals else 0. if complete else None,
                work_overlap_minutes=max(0., (sum(b - a for a, b in refresh_intervals)
                    + sum(b - a for a, b in bookkeeping_intervals) - sum(b - a for a, b in merged)) / 60) if merged else None,
                cpu_minutes=cpu / 60 if merged and not cpu_overlap else 0. if complete else None,
                cpu_overlap=cpu_overlap,
                cpu_scope='refresh_process_only; excludes all worker CPU',
                interval_scope='refresh and observer bookkeeping entry through result preparation; excludes sleep and final measurement flush',
                cpu_day_allocation='proportional for attempts crossing midnight',
                observation_intervals=_render_intervals(merged),
                attempt_observation_intervals=_render_intervals(merged),
                refresh_observation_intervals=_render_intervals(refresh_intervals),
                bookkeeping_observation_intervals=_render_intervals(bookkeeping_intervals),
                attempts=refresh['count'], failed_attempts=refresh['failed'], incomplete_attempts=refresh['incomplete'],
                bookkeeping_attempts=bookkeeping['count'], failed_bookkeeping_attempts=bookkeeping['failed'],
                incomplete_bookkeeping_attempts=bookkeeping['incomplete'],
                measurement_error_attempts=refresh['errors'],
                measurement_error_bookkeeping_attempts=bookkeeping['errors'],
                clock_uncertain_attempts=refresh['uncertain'],
                clock_uncertain_bookkeeping_attempts=bookkeeping['uncertain'], journal_error=corrupt,
                lock_wait_ms=wait_ms if merged else None, retention_utc_days=SLOTS,
                latest_attempt_finished_at=last.get('finished_at'),
                latest_bookkeeping_finished_at=last_bookkeeping.get('finished_at'),
                pending_sources=last.get('pending_sources'), release_id=last.get('release_id'), **service)
