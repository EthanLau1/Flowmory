"""Portable project documents. No local paths, capabilities or automatic activation."""
from __future__ import annotations

import re

from flowmory.decision_state import decode, digest, encode, resolve, text, validate
from flowmory.decision_store import ledger, require_project, authorized, backup_guards, current_guards, portable_rows
from flowmory.privacy import redact_text

FORMAT = 'project-export/v1'
SELECTION = b'Flowmory/project-selection/v1\x00'
PORTABLE = 'state/decisions-review.json'


def package(pid, rows, keys=None):
    if keys is not None:
        if not isinstance(keys, list) or not keys:
            raise ValueError('invalid_selection')
        project_keys = {r['key'] for r in rows if r['task'] is None}
        choices = set()
        for item in keys:
            if not isinstance(item, dict) or set(item) != {'task', 'key'}:
                raise ValueError('select_task_and_key')
            task = item['task']
            choices.add((None if task is None else text(task, 256), text(item['key'], 256)))
        if len(choices) != len(keys) or not choices <= {(r['task'], r['key']) for r in rows}:
            raise ValueError('invalid_selection')
        rows = [r for r in rows if (r['task'], r['key']) in choices]
        if any(task and (None, key) not in choices and key in project_keys for task, key in choices):
            raise ValueError('project_predecessor_required')
    content = dict(format=FORMAT, project=pid, events=rows)
    return {**content, 'sha256': digest(content)}


def review(value):
    if (not isinstance(value, dict) or set(value) != {'format', 'project', 'events', 'sha256'}
            or value['format'] != FORMAT or not isinstance(value['events'], list)
            or len(value['events']) > 10000):
        raise ValueError('unknown_project_format')
    rows = [validate(row) for row in value['events']]
    ids = {row['id'] for row in rows}
    if (len(ids) != len(rows) or any(not set(r['parents']) <= ids for r in rows)
            or package(text(value['project'], 256), rows)['sha256'] != value['sha256']):
        raise ValueError('invalid_project_history')
    resolve(rows)
    return rows


def export(root, pid, keys=None):
    require_project(root, pid)
    data = ledger(root)
    doc = package(pid, portable_rows(data, pid, current_guards(root)), keys)
    rows = review(doc)
    if len(encode(doc)) > 4 * 1024 * 1024:
        raise ValueError('reduce_export_selection')
    # Replacing text would invalidate the source evidence. Ask for a smaller selection.
    for value in [pid, *(v for row in rows for v in row.values() if isinstance(v, str))]:
        if redact_text(value)[1] or re.search(
                r'(?:^|[\s\x22\x27\x60=:(\[<])(?:/(?!/)|[A-Za-z]:[\\/]|\\\\|~/)|file://', value, re.I):
            raise ValueError('private_content_in_selection')
    lines = ['# Project decisions', '', 'Project: ' + encode(pid).decode(),
             'Review before reuse. Evidence references are digests only.',
             'Later withdrawals may be missing. Task overrides require new local approval.']
    states = resolve(rows)
    for title, kinds in [('Current', {'active'}), ('Pending — do not execute', {'unresolved', 'conflicted', 'incomplete'}),
                         ('Withdrawn — history only', {'withdrawn'})]:
        lines.extend(['', '## ' + title])
        for r in states:
            if r['state'] in kinds:
                lines.extend(['', '    ' + encode(r).decode()])
    lines.extend(['', '## Event history — not current instructions'])
    lines.extend('    ' + encode(row).decode() for row in rows)
    return {'package': doc, 'markdown': '\n'.join(lines) + '\n', 'bytes': len(encode(doc))}


def backup_bytes(root):
    allowed = set(authorized(root).values())
    data = ledger(root)
    eligible = sorted(allowed.intersection(data['projects']))
    index, reason = backup_guards(root) if eligible else ({}, None)
    projects = [package(pid, portable_rows(data, pid, index, review_only=bool(reason)))
                for pid in eligible]
    for doc in projects:
        review(doc)
    raw = encode({'format': 'decision-review/v1', 'projects': projects})
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError('decision_review_capacity')
    return raw


def inspect_backup(raw):
    value = decode(raw)
    if not isinstance(value, dict) or value.get('format') != 'decision-review/v1':
        raise ValueError('invalid_decision_backup')
    projects = value['projects']
    if not isinstance(projects, list):
        raise ValueError('invalid_project_list')
    for doc in projects:
        review(doc)
    if len({p['project'] for p in projects}) != len(projects):
        raise ValueError('duplicate_project')
    return projects


def restored_document(root, job, pid):
    """Read only this project's reviewed data from a locally approved restore."""
    import hashlib
    from flowmory.backup import _read_snapshot_file
    from flowmory.local_tools import _restore_binding_receipt

    require_project(root, pid)
    path, receipt = _restore_binding_receipt(root, job)
    raw = _read_snapshot_file(path.parent / 'decisions-review.json', max_bytes=8 * 1024 * 1024)
    if receipt['manifest']['file_hashes'].get(PORTABLE) != hashlib.sha256(raw).hexdigest():
        raise ValueError('unverified_restore_document')
    for doc in inspect_backup(raw):
        if doc['project'] == pid:
            return doc
    raise ValueError('missing_review_project')
