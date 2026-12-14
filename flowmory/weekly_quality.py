"""Opt-in synthetic checks after a complete Flowmory refresh.

Adapted from LLM-WorkMem weekly_quality.py and weekly_fixtures.py (822b021).
Copyright (c) 2026 Xuan Guo. MIT; see LICENSE.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from flowmory import collection
from flowmory.backup import _read_snapshot_file
from flowmory.federation_resolve import resolve_claims
from flowmory.memory_federation import _load_release
from flowmory.query import run_query
from flowmory.runtime_lock import guard
from flowmory.unified_products import read
from flowmory.user_scope import ensure_user_scope

POLICY = Path('state/schedule-policy.json')
CHECKS = {'dedup', 'explicit_replacement', 'conflict', 'withdrawal', 'exact_rank'}
RETRY_INTERVAL = timedelta(hours=1)


def _resolution_checks() -> dict[str, bool]:
    def claim(name, statement, *, tool='codex', scope='global', **fields):
        source = f'raw/tool-snapshots/{tool}/current/{name}.md'
        return dict(claim_id=name, statement=statement, tool=tool, scope=scope,
                    captured_at='2026-02-01T00:00:00+00:00', source_type='native',
                    source_path=source, evidence=[source], **fields)

    rows = [
        claim('duplicate-a', 'Always preserve source evidence.'),
        claim('duplicate-b', 'Always preserve source evidence.', tool='opencode'),
        claim('old-value', 'Former transport is local.'),
        claim('new-value', 'Current transport is sealed.', tool='opencode', supersedes='old-value'),
        claim('foreign-value', 'Foreign selector is active.', scope=['adhoc-1111111111111111']),
        claim('foreign-attempt', 'New selector is local.', supersedes='foreign-value'),
        claim('conflict-a', 'Model choice: use model A for local speed.'),
        claim('conflict-b', 'Model choice: use model B for local speed.', tool='opencode'),
    ]
    resolved = {row['claim_id']: row for row in
                resolve_claims(rows, datetime(2026, 1, 1, tzinfo=timezone.utc))}
    duplicates = [resolved[name] for name in ('duplicate-a', 'duplicate-b')]
    active = [row for row in duplicates if row['status'] == 'active']
    old, new = resolved['old-value'], resolved['new-value']
    left, right = resolved['conflict-a'], resolved['conflict-b']
    return {
        'dedup': len(active) == 1
        and {source['tool'] for source in active[0]['provenance']} == {'codex', 'opencode'}
        and len(active[0]['provenance']) == 2
        and sum(row['status'] == 'co_support' for row in duplicates) == 1,
        'explicit_replacement': old['status'] == 'superseded'
        and old.get('superseded_by') == 'new-value' and new['status'] == 'active'
        and [source['claim_id'] for source in new.get('superseded_provenance', ())] == ['old-value']
        and resolved['foreign-value']['status'] == 'active',
        'conflict': left['status'] == right['status'] == 'conflicted'
        and left.get('conflict_with') == ['conflict-b'] and right.get('conflict_with') == ['conflict-a'],
    }


def _withdrawal_check(base: Path) -> bool:
    root, home = base / 'runtime', base / 'home'
    (root / 'state').mkdir(parents=True)
    home.mkdir()
    collection._write_json(root, Path('state/demo-config.json'), {'home': str(home)})
    sources, markers = [], {}
    for name in ('removed', 'kept'):
        source = base / f'{name}.md'
        marker = f'Always retain the {name} synthetic evidence.'
        source.write_text(f'- {marker}\n', encoding='utf-8')
        markers[name] = marker
        sources.append(dict(path=str(source), tool='codex', category='workflow', scope='global'))
    removed = Path(sources[0]['path'])
    original = removed.read_bytes()
    config = Path(collection.CONFIG)
    collection._write_json(root, config, {'sources': sources})
    collection._advance_refresh(root)
    before = read(root)
    if before['status'] != 'ok' or not all(marker in before['markdown'] for marker in markers.values()):
        return False
    collection._write_json(root, config, {'sources': sources[1:]})
    revoked = read(root)
    collection._advance_refresh(root)
    after = read(root)
    return (markers['removed'] not in revoked['markdown'] and after['status'] == 'ok'
            and before['release_id'] != after['release_id'] and markers['kept'] in after['markdown']
            and markers['removed'] not in after['markdown'] and removed.read_bytes() == original)


def _rank_check(root: Path) -> bool:
    pages = root / 'wiki/concepts'
    pages.mkdir(parents=True)

    def page(slug, title, age=''):
        (pages / f'{slug}.md').write_text(
            f'---\ntitle: {title}\ntype: concept\ntags: [workflow, memory]\nupdated: {age}\n'
            f'---\n\n# {slug}\n\nTool harvest automation workflow.\n', encoding='utf-8')

    page('tool-harvest', 'tool-harvest', '2000-01-01')
    for index in range(110):
        page(f'reference-{index}', f'Tool harvest automation workflow {index}')
    hits = run_query(root, 'tool harvest automation workflow', limit=3).hits
    if not hits or hits[0].reasons[:1] != ('exact-slug:tool-harvest',):
        return False
    page('second-plan', 'Second plan')
    return all(not reason.startswith('exact-slug:')
               for question in ('tool, harvest', 'pre-tool-harvest', 'tool-harvest-backup',
                                'tool harvest or second plan')
               for hit in run_query(root, question, limit=3).hits for reason in hit.reasons)


def _enabled(root: Path) -> bool:
    try:
        policy = json.loads(_read_snapshot_file(root / POLICY, max_bytes=64 * 1024))
    except (OSError, ValueError):
        return False
    return isinstance(policy, dict) and policy.get('weekly_quality') is True


def _identity(root: Path) -> tuple[dict, Path]:
    year, week, _ = datetime.now().astimezone().date().isocalendar()
    label = f'{year}-W{week:02}'
    modules = ('weekly_quality', 'collection', 'source_capture', 'federation_resolve',
               'memory_federation', 'unified_products', 'query')
    digest = hashlib.sha256()
    for module in modules:
        digest.update(hashlib.sha256(Path(__file__).with_name(f'{module}.py').read_bytes()).digest())
    return (
        dict(schema_version=1, week=label, suite_sha256=digest.hexdigest(),
             owner_id=ensure_user_scope(root, create=False)),
        Path('state/weekly-quality') / f'{label}.json',
    )


def _already_attempted(root: Path, path: Path, identity: dict) -> bool:
    try:
        receipt = json.loads(_read_snapshot_file(root / path, max_bytes=8192))
        if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in identity.items()):
            return False
        checks = receipt.get('checks')
        if receipt.get('status') == 'passed':
            return isinstance(checks, dict) and set(checks) == CHECKS and all(v is True for v in checks.values())
        when = datetime.fromisoformat(receipt['checked_at'])
        age = datetime.now(timezone.utc) - when
        return timedelta(0) <= age < RETRY_INTERVAL
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _release_is_current(root: Path, release: str) -> bool:
    payload = _load_release(root, require_digest=True)
    return payload.get('status') != 'paused' and payload.get('release_id') == release


def run_after_refresh(root: Path, result: dict) -> dict | None:
    """Record a synthetic result locally. Never change the refresh outcome."""
    publication = result.get('publication', {})
    release = publication.get('release_id')
    if (result.get('status') != 'ok' or publication.get('status') != 'ok' or not release
            or not result.get('coverage', {}).get('complete') or not _enabled(root)):
        return None
    try:
        identity, path = _identity(root)
        with guard(root, read_only=True):
            if _already_attempted(root, path, identity) or not _release_is_current(root, release):
                return None
        checks = {}
        try:
            with TemporaryDirectory(prefix='flowmory-weekly-quality-') as temporary:
                base = Path(temporary).resolve(strict=True)
                checks = {**_resolution_checks(), 'withdrawal': _withdrawal_check(base / 'withdrawal'),
                          'exact_rank': _rank_check(base / 'ranking')}
            status = 'passed' if set(checks) == CHECKS and all(checks.values()) else 'failed'
        except Exception:
            status = 'retry'
        with guard(root, recover_pending=False):
            if (not _enabled(root) or _identity(root) != (identity, path)
                    or _already_attempted(root, path, identity)
                    or not _release_is_current(root, release)):
                return None
            receipt = {**identity, 'release_id': release, 'status': status, 'checks': checks,
                       'checked_at': datetime.now(timezone.utc).isoformat()}
            collection._write_json(root, path, receipt)
        return {'status': status, 'week': identity['week']}
    except (OSError, ValueError, TimeoutError):
        return {'status': 'retry', 'reason': 'weekly_receipt_unavailable'}
