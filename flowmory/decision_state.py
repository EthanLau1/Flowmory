"""Versioned, deterministic decision semantics. Authority is supplied by the caller."""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from graphlib import TopologicalSorter, CycleError


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('duplicate_field')
        return obj
    return json.loads(raw, object_pairs_hook=unique)


def text(value, limit=8192):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit or '\0' in value:
        raise ValueError('invalid_decision_text')
    return value


def event(*, source, project, key, state, body, revision, evidence, parents=(),
          replaces=(), task=None, lineage='main', actor='user', confirmation=None):
    if state not in ('active', 'unresolved', 'withdrawn') or type(revision) is not int or revision < 1:
        raise ValueError('invalid_decision_revision')
    if any(c in text(key, 256) for c in '\n\r'):
        raise ValueError('invalid_decision_key')
    if actor not in ('user', 'rule', 'observation'):
        raise ValueError('invalid_actor')
    if state == 'withdrawn' and body != '':
        raise ValueError('withdrawal_has_body')
    if task is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', text(task, 256)):
        raise ValueError('invalid_task')
    if actor == 'user':
        if not re.fullmatch('[0-9a-f]{64}', text(confirmation, 64)):
            raise ValueError('invalid_confirmation_reference')
    elif confirmation is not None:
        raise ValueError('unexpected_confirmation')
    if any(not isinstance(v, (list, tuple)) or len(set(v)) != len(v) or
           any(not re.fullmatch('[0-9a-f]{64}', text(i, 64)) for i in v)
           for v in (parents, replaces)) or not set(replaces) <= set(parents):
        raise ValueError('invalid_predecessors')
    if not re.fullmatch('[0-9a-f]{64}', text(evidence, 64)):
        raise ValueError('invalid_evidence_reference')
    data = dict(schema=1, source=text(source, 256), project=text(project, 256),
                scope='task' if task else 'project', task=task, key=text(key, 256),
                state=state, body=text(body) if state != 'withdrawn' else '',
                lineage=text(lineage, 256), revision=revision, evidence=text(evidence, 256),
                actor=actor, confirmation=confirmation, parents=sorted(parents),
                replaces=sorted(replaces))
    return dict(data, id=digest(data))


def validate(row):
    if not isinstance(row, dict):
        raise ValueError('invalid_event')
    try:
        rebuilt = event(**{k: v for k, v in row.items() if k not in ('schema', 'scope', 'id')})
    except (TypeError, AttributeError) as exc:
        raise ValueError('invalid_event') from exc
    if encode(rebuilt) != encode(row):
        raise ValueError('invalid_event')
    return rebuilt


def resolve(rows, *, overrides=None):
    """Resolve one bound project. Imported rows require local approval BEFORE admission."""
    indexed = {r['id']: r for r in map(validate, rows) if r['actor'] != 'observation'}
    try:
        order = TopologicalSorter({i: r['parents'] for i, r in indexed.items()}).static_order()
        order = list(order)
    except CycleError as exc:
        raise ValueError('cyclic_decisions') from exc
    heads = defaultdict(set)
    gaps = set()
    versions = defaultdict(set)
    for i in order:
        if i not in indexed:
            continue
        r = indexed[i]
        k = (r['task'], r['key'])
        version = (r['source'], r['project'], r['lineage'], k, r['revision'])
        versions[version].add(i)
        for p in r['parents']:
            old = indexed.get(p)
            if not old:
                gaps.add(k)
            elif (old['task'], old['key']) != k:
                raise ValueError('cross_scope_predecessor')
            elif all(old[f] == r[f] for f in ('source','project','lineage')) and old['revision'] >= r['revision']:
                raise ValueError('non_monotone_revision')
        heads[k].difference_update(r['replaces'])
        heads[k].add(i)
    # Same-version branches stay unresolved until a later event names both.
    for version, branch in versions.items():
        if len(branch) > 1 and branch.intersection(heads[version[3]]):
            gaps.add(version[3])
    results = []
    for (task, key), ids in sorted(heads.items(), key=lambda pair: encode(pair[0])):
        row = indexed[min(ids)]
        state = row['state']
        if any(indexed[i]['state'] == 'withdrawn' for i in ids):
            state = 'withdrawn'
        elif (task, key) in gaps:
            state = 'incomplete'
        elif len(ids) > 1:
            state = 'conflicted'
        elif task and state == 'active' and (None, key) in heads:
            project_heads = heads[None, key]
            if (len(project_heads) != 1 or (None, key) in gaps
                    or indexed[next(iter(project_heads))]['state'] != 'active'
                    or (overrides or {}).get(row['id']) != sorted(project_heads)):
                state = 'conflicted'
        results.append(dict(key=key, task=task, state=state, heads=sorted(ids),
                            body=row['body'] if state in ('active', 'unresolved') else ''))
    return results


def snapshots(records, history=(), checkpoints=None):
    """Replay complete or incremental typed snapshots within one source lineage."""
    if not records or any(not isinstance(r, dict) or r.get('scope') != 'project'
                          or set(r) != {'source', 'project', 'lineage', 'revision', 'parents',
                                        'complete', 'scope', 'payload'} for r in records):
        raise ValueError('invalid_snapshot_envelope')
    versions = {}
    checkpoints = {} if checkpoints is None else checkpoints
    for r in records:
        version = r['revision']
        if type(version) is not int or version < 1 or type(r['complete']) is not bool:
            raise ValueError('invalid_snapshot')
        if digest(versions.setdefault(version, r)) != digest(r):
            raise ValueError('snapshot_fork')
    events, last, missing = [], {}, set()
    lineage = None
    for version, r in sorted(versions.items()):
        identity = (r['source'], r['project'], r['lineage'])
        if not all(isinstance(part, str) and part.strip() for part in identity):
            raise ValueError('invalid_snapshot_identity')
        if lineage is not None and lineage != identity:
            raise ValueError('mixed_lineages')
        if lineage is None:
            book = checkpoints.setdefault(digest(identity), {})
            for old in history:
                if ((old['source'], old['project'], old['lineage']) == identity
                        and old['task'] is None and old['actor'] == 'rule'
                        and old['revision'] > last.get(old['key'], {}).get('revision', 0)):
                    last[old['key']] = old
        lineage = identity
        expected = [f"{r['lineage']}/{version - 1}"] if version > 1 else []
        if r.get('parents', expected) != expected:
            raise ValueError('invalid_snapshot_parent')
        fingerprint = digest(r)
        if str(version) in book:
            if book[str(version)] != fingerprint:
                raise ValueError('snapshot_fork')
            events.extend(e for e in history if e['evidence'] == fingerprint)
            continue
        if version != len(book) + 1:
            raise ValueError('missing_predecessor')
        book[str(version)] = fingerprint
        payload = r['payload']
        if not isinstance(payload, dict):
            raise ValueError('invalid_snapshot_payload')
        active, pending, removed = (payload.get('active', {}), payload.get('unresolved', {}),
                                    payload.get('withdrawn', []))
        if (not isinstance(active, dict) or not isinstance(pending, dict) or not isinstance(removed, list)
                or set(payload) - {'active', 'unresolved', 'withdrawn'} or 'active' not in payload):
            raise ValueError('invalid_snapshot_payload')
        keys = [*active, *pending, *removed]
        if any(not isinstance(k, str) for k in keys) or len(keys) != len(set(keys)):
            raise ValueError('overlapping_decisions')
        if r['complete']:
            for key in sorted(set(last) - set(keys)):
                if last[key]['state'] == 'withdrawn':
                    continue
                missing.add(key)
                parents = [last[key]['id']]
                gap = event(source=r['source'], project=r['project'], lineage=r['lineage'],
                            revision=version, evidence=fingerprint, key=key, actor='rule',
                            state='unresolved', body='Missing from complete snapshot. Review required.',
                            parents=parents, replaces=parents)
                events.append(gap)
                last[key] = gap
        for key in sorted(keys):
            missing.discard(key)
            parents = [last[key]['id']] if key in last else []
            state = 'active' if key in active else 'unresolved' if key in pending else 'withdrawn'
            row = event(source=r['source'], project=r['project'], lineage=r['lineage'],
                        revision=version, evidence=digest(r), key=key, state=state,
                        body=active.get(key, pending.get(key, '')), actor='rule',
                        parents=parents, replaces=parents)
            events.append(row)
            last[key] = row
    return events, sorted(missing)
