"""Current zero-host-mutation native consumption gate.

No accepted passive native channel or trusted host observer is implemented.
Historical callbacks, transport receipts and self-reports remain evidence for
those historical operations; they cannot authorize current native acceptance.
This module only reports that boundary and compares supplied binding metadata.
It never launches a host, reads native configuration or writes evidence.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime

BINDING_FIELDS = ('host_id', 'session_id', 'request_id', 'context_epoch', 'release_id',
                  'owner_id', 'project_id', 'task_id', 'content_sha256')
_SCOPE_FIELDS = {'project_id', 'task_id'}


def status(host_id: str) -> dict:
    """Report current capability independently of registry or receipt claims."""
    return {'host_id': host_id, 'status': 'channel_unavailable',
            'reason': 'no_accepted_zero_host_mutation_native_channel',
            'delivered': False, 'context_verified': False, 'task_verified': False}


def overview(host_ids: Iterable[str]) -> dict:
    return {'status': 'channel_unavailable', 'context_verified': False,
            'task_verified': False, 'hosts': [status(host_id) for host_id in host_ids]}


def _complete(binding: object) -> bool:
    if not isinstance(binding, dict) or any(key not in binding for key in BINDING_FIELDS):
        return False
    for key in BINDING_FIELDS:
        value = binding[key]
        if key in _SCOPE_FIELDS and value is None:
            continue
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            return False
    return (binding['task_id'] is None or binding['project_id'] is not None) and bool(
        re.fullmatch(r'[0-9a-f]{64}', binding['content_sha256']))


def _observation_complete(observed: dict) -> bool:
    source = observed.get('evidence_source')
    if (not isinstance(source, str) or not source.strip() or len(source) > 2048
            or any(ord(character) < 32 for character in source)):
        return False
    timestamp = observed.get('observed_at')
    if not isinstance(timestamp, str) or len(timestamp) > 64:
        return False
    try:
        instant = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        return instant.tzinfo is not None and instant.utcoffset() is not None
    except ValueError:
        return False


def assess_evidence(expected: dict, observed: dict | None) -> dict:
    """Reject mismatched metadata without treating matching claims as proof.

    The expectation must come from the active product and actual current task.
    This diagnostic comparison has no acceptance transition: a trusted passive
    observer and independently checked task result do not yet exist here.
    """
    result = status(expected.get('host_id', '') if isinstance(expected, dict) else '')
    if not _complete(expected):
        return {**result, 'evidence_status': 'invalid_expected_binding'}
    if not _complete(observed):
        return {**result, 'evidence_status': 'incomplete_binding'}
    if not _observation_complete(observed):
        return {**result, 'evidence_status': 'incomplete_observation'}
    mismatches = [key for key in BINDING_FIELDS if observed[key] != expected[key]]
    return {**result, 'evidence_status': 'binding_mismatch' if mismatches else 'untrusted_observation',
            'mismatched_fields': mismatches}
