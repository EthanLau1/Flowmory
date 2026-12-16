"""Bounded, read-only text from the current admitted publication.

Adapted from LLM-WorkMem (MIT, Copyright (c) 2026 Xuan Guo).
"""
import hashlib
import json
import re
import tomllib
from http import HTTPStatus
from pathlib import Path

from flowmory import backup
from flowmory.api_error import ApiError
from flowmory.memory_federation import load_published_memory
from flowmory.privacy import redact_text, redact_value
from flowmory.runtime_lock import runtime_read_locked
from flowmory.source_access import allowed_source

MAX_SOURCE_VIEW_BYTES = 512 * 1024


@runtime_read_locked
def read_published_source(root: Path, claim_id: str, release_id: str) -> dict:
    from flowmory.unified_view import _safe_identifier

    root = root.resolve()
    try:
        published = load_published_memory(root, limit=None)
    except tomllib.TOMLDecodeError:
        raise
    except (ValueError, OSError) as exc:
        raise ApiError(HTTPStatus.CONFLICT, 'E_SOURCE_RELEASE', 'Current publication is unavailable') from exc
    if not release_id or published.get('release_id') != release_id:
        raise ApiError(HTTPStatus.CONFLICT, 'E_SOURCE_RELEASE', 'Publication changed; refresh the source list')
    claim = next((item for item in [*published['claims'], *published['conflicts']]
                  if item.get('scope') != 'task' and _safe_identifier(item.get('claim_id')) == claim_id), None)
    if claim and claim.get('source_type') == 'local-decision':
        from flowmory.decision_store import ledger, require_project
        pid = claim['project_id']
        require_project(root, pid)
        ids = set(claim['event_ids'])
        rows = [r for r in ledger(root)['projects'][pid] if r['id'] in ids and not r['task']]
        if not rows or len(rows) != len(ids):
            raise ApiError(HTTPStatus.CONFLICT, 'E_SOURCE_CHANGED', 'Decision references changed')
        evidence = [{k: r[k] for k in ('id', 'state', 'revision', 'evidence', 'actor', 'parents')} for r in rows]
        content = json.dumps({'references_only': True, 'events': evidence}, indent=2)
        return {'claim_id': claim_id, 'release_id': release_id, 'path': 'decision/' + claim_id,
                'content': content, 'size': len(content.encode()), 'redacted': False}
    target = allowed_source(root, claim.get('source_path')) if claim else None
    expected = claim.get('source_sha256') if claim else None
    if target is None or not isinstance(expected, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected):
        raise ApiError(HTTPStatus.NOT_FOUND, 'E_SOURCE_UNAVAILABLE', 'This entry has no verified text source available')
    try:
        with backup._snapshot_stream(target) as (stream, _):
            data = stream.read(MAX_SOURCE_VIEW_BYTES + 1)
            if len(data) > MAX_SOURCE_VIEW_BYTES:
                raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'E_FILE_TOO_LARGE', 'Source exceeds the 512 KiB view limit')
    except FileNotFoundError as exc:
        raise ApiError(HTTPStatus.NOT_FOUND, 'E_SOURCE_UNAVAILABLE', 'Source is unavailable') from exc
    except (OSError, ValueError) as exc:
        raise ApiError(HTTPStatus.CONFLICT, 'E_SOURCE_CHANGED', 'Source changed or cannot be read safely') from exc
    if hashlib.sha256(data).hexdigest() != expected.lower():
        raise ApiError(HTTPStatus.CONFLICT, 'E_SOURCE_CHANGED', 'Source differs from the published version')
    try:
        decoded = data.decode('utf-8')
        content, redactions = redact_text(decoded)
    except UnicodeDecodeError as exc:
        raise ApiError(HTTPStatus.NOT_FOUND, 'E_SOURCE_UNAVAILABLE', 'Source is not UTF-8 text') from exc
    # Historical JSON sources may predate the current admission filters. Keep
    # original whitespace unless structured credential filtering changes data.
    try:
        structured = json.loads(decoded)
    except ValueError:
        pass
    else:
        safe = redact_value(structured)
        if safe != structured:
            content = json.dumps(safe, ensure_ascii=False, indent=2)
            redactions = (*redactions, 'structured_credentials')
    return {'claim_id': claim_id, 'release_id': release_id,
            'path': redact_text(target.relative_to(root).as_posix())[0], 'content': content,
            'size': len(data), 'redacted': bool(redactions)}
