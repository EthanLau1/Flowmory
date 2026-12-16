"""Owner-local decisions. All mutations run under the existing runtime writer guard."""
from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path

from flowmory.decision_state import decode, digest, encode, event, resolve, text

AUTH = Path('state/decision-authority.json')
LEDGER = Path('state/decisions-v1.json')
CONFIRM = Path('state/decision-confirm.key')
LIMIT = 4 * 1024 * 1024


def _read(root, path, default):
    from flowmory.backup import _read_snapshot_file
    if not os.path.lexists(root / path):
        return default
    return decode(_read_snapshot_file(root / path, max_bytes=LIMIT))


def authority_log(root):
    value = _read(root, AUTH, 0)
    if type(value) is int and value >= 0:
        return {'schema': 1, 'epoch': value, 'changes': [], 'floor': {}}
    if (not isinstance(value, dict) or value.get('schema') != 1
            or type(value.get('epoch')) is not int or value['epoch'] < 0
            or not isinstance(value.get('changes'), list) or not isinstance(value.get('floor'), dict)):
        raise ValueError('invalid_authority_history')
    for entries in value['floor'].values():
        if not isinstance(entries, dict) or any(
                not isinstance(row, dict) or not isinstance(row.get('state'), str)
                or not isinstance(row.get('proof'), str) or type(row.get('present')) is not bool
                for row in entries.values()):
            raise ValueError('invalid_authority_history')
    return value


def bump_authority(root, kind, before, after, *, floor=None):
    """Record intent before changing policy. This journal never grants access."""
    from flowmory.publication import _write_bytes
    value = authority_log(root)
    value['epoch'] += 1
    if floor is not None:
        value['floor'] = floor
    change = dict(epoch=value['epoch'], kind=kind, before=digest(before), after=digest(after))
    if kind == 'bindings':
        change['removed'] = sorted(digest(pair) for pair in set(before.items()) - set(after.items()))
        change['added'] = sorted(digest(pair) for pair in set(after.items()) - set(before.items()))
    value['changes'].append(change)
    raw = encode(value)
    if len(raw) > LIMIT:
        raise ValueError('authority_journal_capacity')
    _write_bytes(root, AUTH, raw)


def withdrawal_checkpoint(root, guards):
    """Preflight a monotonic restriction update. Never import grants or text."""
    log = authority_log(root)
    changed = False
    for slot, entries in guards.items():
        for origin, row in entries.items():
            if row['state'] != 'withdrawn':
                continue
            existing = log['floor'].setdefault(slot, {})
            if existing.get(origin, {}).get('state') != 'withdrawn':
                existing[origin] = row
                changed = True
    if changed:
        raw = encode(log)
        if len(raw) > LIMIT:
            raise ValueError('authority_journal_capacity')
        return raw
    return None


def merged_floor(root, previous):
    floor = authority_log(root)['floor']
    for slot, items in previous.get('decision_guards', {}).items():
        bucket = floor.setdefault(slot, {})
        for origin, entry in items.items():
            if bucket.get(origin, {}).get('state') != 'withdrawn':
                bucket[origin] = entry
    return floor


def replay_local_events(data):
    """Reconstruct each local project by event ID, preserving pre-receipt records."""
    replay = {}
    receipts = data.get('receipts', [])
    if not isinstance(receipts, list):
        raise ValueError('invalid_decision_receipts')
    seen_epoch = 0
    order = {}
    for record in receipts:
        if (not isinstance(record, dict) or type(record.get('epoch')) is not int
                or not seen_epoch < record['epoch'] <= data['epoch']
                or not isinstance(record.get('events'), list)
                or record.get('project') not in data['projects']):
            raise ValueError('invalid_decision_receipt')
        seen_epoch = record['epoch']
        order.setdefault(record['project'], []).extend(record['events'])
    for pid, rows in data['projects'].items():
        by_id = {r['id']: r for r in rows}
        journal = order.get(pid, [])
        recorded = set(journal)
        if (len(by_id) != len(rows) or not recorded <= by_id.keys()
                or any(not set(row['parents']) <= by_id.keys() for row in rows)):
            raise ValueError('incomplete_replay')
        original = [r for r in rows if r['id'] not in recorded]
        rebuilt = original + [by_id[i] for i in dict.fromkeys(journal)]
        if resolve(rebuilt) != resolve(rows):
            raise ValueError('replay_mismatch')
        replay[pid] = rebuilt
    return replay


def reconcile_local_state(root, incoming):
    """Retain local restrictions on an isolated restore. Never import access grants."""
    from flowmory.memory_federation import RELEASE_PATH, _load_release
    from flowmory.project_id import load_approved_project_map
    from flowmory.publication import _write_bytes
    previous = _load_release(root, allow_pending=True)
    if os.path.lexists(root / RELEASE_PATH) and not previous.get('release_id'):
        raise ValueError('unverified_decision_history')
    live = ledger(root)
    replayed = ledger(incoming)
    if digest(live) != digest(replayed) or authority_log(root) != authority_log(incoming):
        raise ValueError('restore_lost_local_changes')
    replayed['projects'] = replay_local_events(live)
    replayed['accepted'] = {}
    replayed['overrides'] = {}
    if os.path.lexists(root / LEDGER):
        _write_bytes(incoming, LEDGER, encode(replayed))
    bump_authority(incoming, 'bindings', load_approved_project_map(root), {},
                   floor=merged_floor(root, previous))


def authorized(root):
    from flowmory.memory_federation import _workspace_bindings
    return {path: pid for path, pid in _workspace_bindings(root).items()
            if Path(path).is_dir() and str(Path(path).resolve()) == path}


def require_project(root, pid):
    if text(pid, 256) not in authorized(root).values():
        raise PermissionError('workspace_unavailable')


def ledger(root):
    data = _read(root, LEDGER, {'schema': 1, 'epoch': 0, 'projects': {}, 'accepted': {}})
    if (not isinstance(data, dict) or data.get('schema') != 1 or type(data.get('epoch')) is not int
            or not isinstance(data.get('projects'), dict) or not isinstance(data.get('accepted'), dict)):
        raise ValueError('invalid_decision_ledger')
    for name in ('native_replacements', 'overrides', 'snapshots', 'bindings'):
        if not isinstance(data.get(name, {}), dict):
            raise ValueError('invalid_decision_metadata')
    for pid, rows in data['projects'].items():
        text(pid, 256)
        if not isinstance(rows, list):
            raise ValueError('invalid_project_history')
        resolve(rows)
        ids = {r['id'] for r in rows}
        if len(ids) != len(rows) or any(not set(r['parents']) <= ids for r in rows):
            raise ValueError('invalid_decision_history')
    return data


def stamp(root, data=None):
    if data is None:
        data = ledger(root)
    log = authority_log(root)
    # Bind the full policy to previews and optimistic writes, even if a
    # withdrawal changed without an approval-map update.
    from flowmory.memory_federation import _load_withdrawn_state
    excluded, forgotten, paused, revisions = _load_withdrawn_state(root)
    return dict(schema=2, authority_epoch=log['epoch'], decision_epoch=data['epoch'],
                authority=digest([authorized(root), excluded, sorted(forgotten), sorted(paused), revisions, log]),
                decisions=digest(data))


def assert_current(root, payload):
    expected = payload.get('decision_stamp')
    if payload.get('renderer_version') == 9 and expected is not None:
        raise ValueError('decision_release_outdated')
    if payload.get('collection_release_id'):
        from flowmory.collection import _health
        health = _health(root)
        # A newer or pending capture leaves the pinned collection readable; an
        # observed integrity failure does not.
        if health.get('status') not in {'not_started', 'ok', 'degraded', 'pending'}:
            raise ValueError('decision_source_unavailable')
    if expected is None:
        if os.path.lexists(root / LEDGER) or os.path.lexists(root / AUTH):
            raise ValueError('decision_release_outdated')
    else:
        # Confirmation tokens bind all policy inputs. A published product pins
        # only the decision ledger. Reads separately filter live withdrawals.
        data = ledger(root)
        journal = authority_log(root)
        if (not isinstance(expected, dict) or expected.get('schema', 1) not in (1, 2)
                or expected.get('decision_epoch') != data['epoch']
                or expected.get('decisions') != digest(data)
                or type(expected.get('authority_epoch')) is not int
                or not 0 <= expected['authority_epoch'] <= journal['epoch']
                or (payload.get('renderer_version', 0) >= 11 and expected.get('schema') != 2)):
            raise ValueError('decision_release_outdated')
        guards = payload.get('decision_guards', {})
        for slot, entries in journal['floor'].items():
            for origin, row in entries.items():
                if (row['state'] == 'withdrawn'
                        and guards.get(slot, {}).get(origin, {}).get('state') != 'withdrawn'):
                    raise ValueError('decision_history_outdated')
        if expected.get('schema', 1) == 1:
            from flowmory.memory_federation import _load_withdrawn_state
            excluded, forgotten, paused, revisions = _load_withdrawn_state(root)
            legacy = digest([authorized(root), excluded, sorted(forgotten), sorted(paused),
                             revisions, digest(journal)])
            if expected.get('authority') not in (legacy, digest([data.get('bindings', {})])):
                raise ValueError('decision_release_outdated')


def _token(root, value, *, create=True):
    from flowmory.publication import _write_bytes
    from flowmory.backup import _read_snapshot_file
    if create and not os.path.lexists(root / CONFIRM):
        _write_bytes(root, CONFIRM, secrets.token_bytes(32), immutable=True)
    key = _read_snapshot_file(root / CONFIRM, max_bytes=32)
    if len(key) != 32:
        raise ValueError('confirmation_unavailable')
    return hmac.digest(key, encode(value), 'sha256').hex()


def _source(row):
    return row.get('decision_origin') or digest([
        row.get('tool'), row.get('source_type'), row.get('source_path'), row.get('source_label')])


def _scope(row):
    scope = row.get('scope')
    if isinstance(scope, list) and len(scope) == 1:
        return scope[0]
    if scope in ('project', 'task'):
        return row.get('project_id')
    return None


def guard_index(root, claims, previous):
    """Preserve missing sources and withdrawals in the committed release, without private text."""
    out = {}
    for slot, sources in merged_floor(root, previous).items():
        out[slot] = {origin: dict(value, present=False) for origin, value in sources.items()}
    seen = set()
    for row in claims:
        pid, key, state = _scope(row), row.get('decision_key'), row.get('decision_state')
        if not pid or not key or not state:
            continue
        slot = digest([pid, row.get('task_id'), key])
        origin = _source(row)
        bucket = out.setdefault(slot, {})
        old = bucket.get(origin)
        proof = digest([origin, row.get('source_sha256'), state])
        if old and old['state'] == 'withdrawn' and state != 'withdrawn':
            # A disappearing heading or a new file is never explicit reactivation.
            state = 'withdrawn'
        elif (slot, origin) in seen and old['proof'] != proof and state != 'withdrawn':
            state = 'conflicted'
        bucket[origin] = dict(proof=proof, state=state, present=True)
        seen.add((slot, origin))
    return out


def _witnesses(index, pid, task, key):
    return sorted(digest([origin, value]) for origin, value in
                  index.get(digest([pid, task, key]), {}).items())


def current_guards(root):
    index, reason = backup_guards(root)
    if reason:
        raise ValueError(reason)
    return index


def backup_guards(root):
    """Only full, review-only archives may use an incomplete guard snapshot."""
    from flowmory import collection, memory_federation as mf, publication
    previous = mf._load_release(root, allow_pending=True)
    if os.path.lexists(root / mf.RELEASE_PATH) and not previous.get('release_id'):
        raise ValueError('decision_history_unavailable')
    if publication.pending(root):
        return guard_index(root, [], previous), 'publication_pending'
    health = collection._health(root)
    if health.get('status') not in {'not_started', 'ok', 'degraded'}:
        return guard_index(root, [], previous), 'source_coverage_incomplete'
    captured = mf._current_collection(root)
    if (previous.get('collection_release_id') or health.get('release_id')) and not captured:
        return guard_index(root, [], previous), 'source_coverage_incomplete'
    if any(s.get('state') == 'error' for s in captured.get('sources', [])):
        return guard_index(root, [], previous), 'source_coverage_incomplete'
    check_snapshots(captured, previous)
    native = [row for tool in mf._source_tools(root) for row in mf._extract_claims(root, tool)]
    native.extend(mf._collection_claims(root, captured))
    return guard_index(root, native, previous), None


def effective_rows(data, pid, index):
    """Shared by the publisher, preview, export and both backup variants."""
    overrides = data.get('overrides', {}).get(pid, {})
    results = resolve(data['projects'].get(pid, []), overrides=overrides)
    for row in results:
        task, key = row['task'], row['key']
        slots = index.get(digest([pid, task, key]), {})
        known = (data.get('native_replacements', {}).get(pid, {}).get(row['heads'][0], [])
                 if len(row['heads']) == 1 else [])
        outstanding = [v for origin, v in slots.items() if digest([origin, v]) not in known]
        if any(v['state'] == 'withdrawn' for v in outstanding):
            row.update(state='withdrawn', body='')
        elif outstanding and row['state'] != 'withdrawn':
            state = 'incomplete' if any(not v['present'] for v in outstanding) else 'conflicted'
            row.update(state=state, body='')
        if task and row['state'] == 'active' and index.get(digest([pid, None, key])):
            row.update(state='conflicted', body='')
    return results


def portable_rows(data, pid, index, *, review_only=False):
    """Carry restrictive projections as causal events, never as executable defaults."""
    rows = list(data['projects'].get(pid, []))
    by_id = {r['id']: r for r in rows}
    for result in effective_rows(data, pid, index):
        heads = result['heads']
        # Retain all original events but never transport an unverified active head.
        if review_only and result['state'] == 'active':
            result.update(state='unresolved', body='')
        if result['state'] == 'active' or (len(heads) == 1 and
                (by_id[heads[0]]['state'] == result['state'] or
                 (by_id[heads[0]]['state'] == 'unresolved' and result['state'] != 'withdrawn'))):
            continue
        withdrawn = result['state'] == 'withdrawn'
        evidence = digest([result, _witnesses(index, pid, result['task'], result['key'])])
        rows.append(event(source='projection', project=pid, lineage=evidence, revision=1,
                          task=result['task'], key=result['key'], actor='rule', evidence=evidence,
                          state='withdrawn' if withdrawn else 'unresolved',
                          body='' if withdrawn else 'Review missing or competing source evidence.',
                          parents=heads, replaces=heads))
    return rows


def transact(root, pid, operation, request, session, token=None):
    from flowmory.publication import _write_bytes
    from flowmory.memory_federation import RELEASE_PATH
    require_project(root, pid)
    data = ledger(root)
    base = stamp(root, data)
    release = _read(root, RELEASE_PATH, {}).get('release_id')
    identity = digest([session, pid, operation, request])
    if token and data['accepted'].get(digest(token)) == identity:
        return {'status': 'already_applied', 'epoch': data['epoch']}
    rows = data['projects'].get(pid, [])
    index = current_guards(root)
    effective = effective_rows(data, pid, index)
    existing = {r['id'] for r in rows}
    if operation == 'list':
        return dict(status='ok', release=release, stamp=base, decisions=effective, history=rows)
    native = []
    missing = []
    override = None
    if operation == 'correct':
        if set(request) - {'key', 'task', 'state', 'body', 'override'}:
            raise ValueError('unsupported_decision_fields')
        key = text(request['key'], 256)
        task = request.get('task')
        from flowmory.collection import IDENTIFIER
        if task is not None and not IDENTIFIER.fullmatch(text(task, 256)):
            raise ValueError('invalid_task')
        heads = next((r['heads'] for r in effective if (r['key'], r['task']) == (key, task)), [])
        native = _witnesses(index, pid, task, key)
        if request.get('override') is True:
            project = next((r for r in effective if not r['task'] and r['key'] == key), None)
            if (not task or request['state'] != 'active' or not project or project['state'] != 'active'
                    or index.get(digest([pid, None, key]))):
                raise ValueError('task_override_not_allowed')
            override = project['heads']
        revision = 1 + max((r['revision'] for r in rows if r['source'] == 'local'), default=0)
        incoming = [event(source='local', project=pid, task=task, revision=revision,
                          key=key, state=request['state'], body=request.get('body', ''),
                          parents=heads, replaces=heads, evidence=digest([request, native]),
                          confirmation=digest([operation, pid, request, heads, native]))]
    elif operation == 'import':
        from flowmory.project_export import review, restored_document
        if set(request) == {'restore_job_id'}:
            document = restored_document(root, request['restore_job_id'], pid)
        elif set(request) == {'raw'}:
            document = decode(request['raw'])
        elif set(request) == {'package'}:
            document = request['package']
        else:
            raise ValueError('ambiguous_import')
        if isinstance(document, list):
            from flowmory.decision_state import snapshots
            incoming, missing = snapshots(document, rows, data.setdefault('snapshots', {}).setdefault(pid, {}))
        else:
            incoming = review(document)
        # A foreign chain may never replace a locally recorded withdrawal.
        local_withdrawals = {i for current in effective if current['state'] == 'withdrawn'
                             for i in current['heads']}
        if any(r['id'] not in existing and r['state'] != 'withdrawn' and local_withdrawals.intersection(r['replaces'])
               for r in incoming):
            raise ValueError('explicit_local_reactivation_required')
    else:
        raise ValueError('unknown_decision_operation')
    added = [r for r in incoming if r['id'] not in existing]
    data['projects'][pid] = rows + added
    if operation == 'correct' and added:
        data.setdefault('native_replacements', {}).setdefault(pid, {})[added[0]['id']] = native
        if override:
            data.setdefault('overrides', {}).setdefault(pid, {})[added[0]['id']] = override
    mapped = []
    if operation == 'import':
        bindings = data.setdefault('bindings', {}).setdefault(pid, {})
        for row in incoming:
            original = [row[k] for k in ('source', 'project', 'lineage', 'task', 'key')]
            local = [pid, row['task'], row['key']]
            if bindings.setdefault(digest(original), local) != local:
                raise ValueError('conflicting_project_mapping')
            mapped.append(dict(event=row['id'], original=original, target=local))
    after = effective_rows(data, pid, index)
    if operation == 'import':
        stopped = {(r['task'], r['key']) for r in effective if r['state'] == 'withdrawn'}
        if any((r['task'], r['key']) in stopped and r['state'] != 'withdrawn' for r in after):
            raise ValueError('explicit_local_reactivation_required')
    # Preserve the source identity while counting every input exactly once.
    reconciliation = [{'id': r['id'], 'result': 'duplicate' if r['id'] in existing else
                       'observation' if r['actor'] == 'observation' else 'event'} for r in incoming]
    binding = [identity, release, base, incoming, native, digest(index), after, missing, mapped]
    expected = _token(root, binding)
    if token is None:
        return dict(status='preview', release=release, stamp=base, before=effective, after=after,
                    reconciliation=reconciliation, mapping=mapped, missing=missing, native_sources=native, events=incoming, added=len(added), confirmation=expected)
    if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(expected, token):
        raise ValueError('decision_preview_expired')
    if not added and (digest(data) == base['decisions'] or
                      (operation == 'import' and not isinstance(document, list))):
        return dict(status='already_applied', epoch=data['epoch'])
    require_project(root, pid)
    if stamp(root) != base or current_guards(root) != index:
        raise ValueError('decision_preview_expired')
    data['accepted'][digest(token)] = identity
    data.setdefault('receipts', []).append(dict(
        operation=operation, project=pid, base_release=release, epoch=data['epoch'] + 1,
        evidence=digest(request), events=[r['id'] for r in added], authority_epoch=base['authority_epoch'],
        mapping_sha256=digest(mapped), approval=digest(token), result_sha256=digest(after)))
    data['epoch'] += 1
    raw = encode(data)
    if len(data['projects'][pid]) > 10000 or len(raw) > LIMIT:
        raise ValueError('decision_capacity')
    _write_bytes(root, LEDGER, raw)
    return dict(status='republish_required', epoch=data['epoch'])


def published_rows(root, data, index):
    """Represent pending items as non-executable notices for the legacy claim reader."""
    allowed = set(authorized(root).values())
    for pid in sorted(data['projects']):
        if pid not in allowed:
            continue
        for current in effective_rows(data, pid, index):
            active = current['state'] == 'active'
            task, key = current['task'], current['key']
            statement = f"{key}: {current['body']}" if active else f"Pending confirmation · {key}"
            if current['state'] == 'unresolved':
                statement += ' · ' + current['body']
            yield dict(claim_id='claim-' + digest([pid, task, key])[:20], statement=statement,
                       normalized=statement, subject=key, project_id=pid, project_ids=[pid],
                       scope='task' if task else 'project', task_id=task, required=True,
                       decision_key=key, decision_state=current['state'], event_ids=current['heads'],
                       task_override=bool(task and active and len(current['heads']) == 1 and
                                          current['heads'][0] in data.get('overrides', {}).get(pid, {})),
                       source_type='local-decision', source_label='decision/' + current['heads'][0],
                       tool='flowmory', source_role='rule', source_path='', line=0, end_line=0,
                       source_sha256=digest(current), section=['Decisions' if active else 'Open questions'],
                       source_metadata={'type': 'decision' if active else 'observation'},
                       authority='local-decision', status='active' if active else 'conflicted',
                       kind='decision', priority=0, evidence=[], conflict_with=[])


def combine(source_claims, local, index):
    """Keep pending items out of legacy winner selection, including native snapshots."""
    ordinary, notices = [], []
    by_key = {(r['project_id'], r.get('task_id'), r['decision_key']): r for r in local}
    groups = {}
    for row in source_claims:
        if not row.get('decision_state'):
            ordinary.append(row)
            continue
        pid = _scope(row)
        key = row.get('decision_key')
        # Unkeyed notes and multi-project sources cannot override a scoped decision.
        if not pid or not key:
            if row['decision_state'] == 'active':
                note = dict(row, delivery_role='history', evidence_kind='observation')
                note.pop('decision_state')
                ordinary.append(note)
            elif row['decision_state'] != 'withdrawn':
                notices.append(dict(row, status='conflicted', required=True, conflict_with=[],
                                    statement='Pending confirmation · ' + row['statement']))
            continue
        identity = (pid, row.get('task_id'), key)
        target = by_key.get(identity)
        if target is not None:
            continue
        groups.setdefault(identity, []).append(row)
    for identity, rows in groups.items():
        guards = index.get(digest(identity), {})
        states = {r['decision_state'] for r in rows}
        if any(g['state'] == 'withdrawn' for g in guards.values()) or 'withdrawn' in states:
            continue
        if any(not g['present'] or g['state'] == 'conflicted' for g in guards.values()):
            states.add('conflicted')
        sources = {r.get('source_sha256') for r in rows}
        if states == {'active'} and len(sources) == 1:
            ordinary.extend(rows)
            continue
        state = 'unresolved' if states == {'unresolved'} else 'conflicted'
        for row in rows:
            notices.append(dict(row, status='conflicted', decision_state=state,
                                required=True, conflict_with=[],
                                statement='Pending confirmation · ' + row['statement']))
    return ordinary, notices + [row for row in local if row['decision_state'] != 'withdrawn']


def check_snapshots(collection, previous):
    """Retain only opaque source identities and version proofs across releases."""
    import re
    watermarks = dict(previous.get('decision_sources', {}))
    present = set()
    for item in collection.get('items', []):
        if item.get('category') != 'memory' or item.get('scope') != 'project':
            continue
        body = item.get('text', '')
        if '<!-- lwm-decision-snapshot:' not in body:
            continue
        markers = re.findall(r'(?m)^<!-- lwm-decision-snapshot: (\{.*\}) -->$', body)
        if len(markers) != 1:
            raise ValueError('invalid_decision_metadata')
        meta = decode(markers[0])
        if not isinstance(meta, dict) or meta.get('schema_version') != 1:
            raise ValueError('unknown_decision_schema')
        version = meta.get('version')
        if type(version) is not int or version <= 0:
            raise ValueError('invalid_decision_version')
        for origin in item['provenance']:
            identity = digest([item['project_id'], origin['tool'], origin['source_id'], origin['path']])
            old = watermarks.get(identity)
            if old and (old['version'] > version or
                        (old['version'] == version and old['sha256'] != origin['sha256'])):
                raise ValueError('decision_source_regressed')
            present.add(identity)
            watermarks[identity] = dict(version=version, sha256=origin['sha256'])
    for identity, entry in watermarks.items():
        watermarks[identity] = dict(entry, missing=identity not in present)
    return watermarks
