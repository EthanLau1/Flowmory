"""Bounded optimistic preparation of the existing federation compiler.

Only owned runtime inputs are inventoried. No runtime clone, native configuration
copy, model call or alternative resolver is introduced. Inode/version membership
is checked again under the writer before any prepared output is committed.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path

from flowmory import publication
from flowmory.backup import MANIFEST_FILENAME, _read_snapshot_file

# Separate ceilings for validation of existing owned evidence, not permission
# to enlarge the collector's 32 MiB / 2,000-file native publication policy.
MAX_INPUT_FILES = 20_000
MAX_INPUT_BYTES = 256 * 1024 * 1024
MAX_VISITS = 40_000
COMPILE_SECONDS = 30.0
VALIDATION_SECONDS = 1.0
_RELEASE = re.compile(r'release-[A-Za-z0-9T-]+\Z')
_COLLECTION = re.compile(r'collection-[0-9a-f]{64}\Z')
# Compiler inputs, not an inventory of all operational state. Authentication,
# backup, retry and daily measurement churn must not invalidate content work.
_INPUTS = (
    'state/user-scope.json', 'state/demo-config.json', 'state/tool-registry.json',
    'state/approved-project-map.json', 'state/project-map.json',
    'state/workspace-sharing.json', 'state/decision-authority.json', 'state/decisions-v1.json',
    'state/native-capture.json', 'state/local-withdrawn-ledger.json',
    'state/behavior/current.json', 'state/candidates', 'state/analysis/candidates',
    'state/receipts/tools', 'state/collection/current.json',
    'state/federation/claims.json',
    'state/federation/published-view-manifest.json', 'state/federation/release.json',
    'state/federation/config.json', 'state/federation/withdrawn.json',
    'state/federation/version-lock.json',
    'raw/events/processed', 'raw/tool-snapshots', 'wiki/read', 'wiki/unified',
    '.restore-transactions', '.restore-transaction.json', 'GLOBAL.md',
    'flowmory-collection.json', 'flowmory-sources.json', MANIFEST_FILENAME,
)


class InputsChanged(ValueError):
    """An optimistic candidate must be discarded, never committed partially."""


class PreparationUnavailable(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__('Federation preparation unavailable: ' + reason)


def _signature(info) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns]


def _json(root: Path, relative: Path, *, max_bytes: int = 4 * 1024 * 1024) -> dict:
    try:
        value = json.loads(_read_snapshot_file(root / relative, max_bytes=max_bytes))
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}


def _selected_versions(root: Path, *, binding_receipts: list[Path]) -> list[Path]:
    """Unreferenced immutable history is not a mutable preparation dependency."""
    def previous_json(relative, *, max_bytes=4 * 1024 * 1024):
        try:
            return _json(root, relative, max_bytes=max_bytes)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if not publication.pending(root):
                raise
            # A valid pending intent can replace the exact previous pointer it
            # recorded, even if that old selector was malformed. Its raw inode
            # remains fingerprinted; inspection still checks the journaled
            # previous-pointer hash and every staged body before promotion.
            return {}
    pointer = previous_json(publication.POINTER)
    release = pointer.get('release_id')
    selected = []
    payload = {}
    if isinstance(release, str) and _RELEASE.fullmatch(release):
        selected.extend((publication.RELEASES / f'{release}.json',
                         publication.RELEASES / f'{release}-workflow.md',
                         publication.RELEASES / f'{release}-conflicts.md',
                         publication.RELEASES / release))
        payload = previous_json(publication.RELEASES / f'{release}.json', max_bytes=MAX_INPUT_BYTES)
        reference = payload.get('restored_snapshot')
        path = reference.get('release_path') if isinstance(reference, dict) else None
        if isinstance(path, str) and re.fullmatch(r'state/federation/releases/release-[A-Za-z0-9T-]+\.json', path):
            selected.append(Path(path))
    collections = (payload.get('collection_release_id'),
                   _json(root, Path('state/collection/current.json')).get('release_id'))
    for version in collections:
        if isinstance(version, str) and _COLLECTION.fullmatch(version):
            selected.append(Path('state/collection/releases') / (version + '.json'))
    # Historical authorization reads only the plan named by a binding receipt.
    # Reuse the bounded receipt inventory, not all obsolete plans. This is only
    # dependency selection: the compiler still validates the complete approval.
    plans = set()
    for path in binding_receipts:
        try:
            receipt = _json(root, path, max_bytes=1024 * 1024)
        except (OSError, ValueError, TypeError):
            # Invalid receipts cannot authorize restored history. Their inode
            # remains an input, so fixing one still cancels the candidate.
            continue
        digest = receipt.get('plan_hash')
        if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
            plans.add(Path('state/tool-binding-plans') / f'{digest}.json')
    selected.extend(sorted(plans))
    return selected


def input_fingerprint(root: Path, *, deadline: float | None = None,
                      selected_versions: list[str] | None = None,
                      active_source_tools: list[str] | None = None,
                      collected_override: bool = False) -> dict:
    """Descriptor-bound complete membership and versions, excluding runtime noise."""
    root = root.resolve()
    entries = {}
    snapshot_bytes = {}
    files = visits = total = 0
    def check():
        nonlocal visits
        visits += 1
        if visits > MAX_VISITS or deadline is not None and time.monotonic() >= deadline:
            raise InputsChanged('Federation input validation budget exceeded')
    def visit(relative: Path, *, selected: bool = False):
        nonlocal files, total
        check()
        key = relative.as_posix()
        if key in entries:
            return
        try:
            parent = publication._directory(root, relative.parent)
        except FileNotFoundError:
            return False
        try:
            try:
                info = os.stat(relative.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise InputsChanged('Unsafe federation input')
        finally:
            os.close(parent)
        if stat.S_ISREG(info.st_mode):
            entries[key] = _signature(info)
            files += 1
            parts = relative.parts
            if len(parts) >= 4 and parts[:2] == ('raw', 'tool-snapshots') and parts[3] == 'current':
                snapshot_bytes[parts[2]] = snapshot_bytes.get(parts[2], 0) + info.st_size
            else:
                total += info.st_size
            if files > MAX_INPUT_FILES or total > MAX_INPUT_BYTES:
                raise InputsChanged('Owned federation input capacity exceeded')
            return True
        directory = publication._directory(root, relative)
        try:
            names = []
            if relative.parent == Path('raw/tool-snapshots'):
                names = ['current']
            elif relative.parent == Path('.restore-transactions'):
                names = ['activation.json', 'restored-release.json', 'restored-collection.json']
            else:
                with os.scandir(directory) as listing:
                    for entry in listing:
                        check()
                        names.append(entry.name)
            populated = False
            for name in sorted(names):
                if relative in {Path('state/candidates'), Path('state/analysis/candidates'),
                                Path('state/receipts/tools')} and not name.endswith('.json'):
                    continue
                child = relative / name
                populated = visit(child, selected=selected) or populated
            # Staging creates empty output ancestors. Directory timestamps and
            # empty ancestors carry no compiler input, while directory identity
            # remains bound wherever semantic descendants are present.
            source_slot = (relative.name == 'current'
                           and relative.parent.parent == Path('raw/tool-snapshots'))
            if populated or source_slot:
                entries[key] = [info.st_dev, info.st_ino, info.st_mode]
            return populated or source_slot
        finally:
            os.close(directory)
    for name in _INPUTS:
        visit(Path(name))
    # This gate is an input even though ordinary unpublished staging is not.
    visit(publication.PENDING, selected=True)
    # The compiler extracts only active snapshot bodies. Inactive paths still
    # have full no-follow metadata/membership guards for historical withdrawals,
    # but their unused body bytes cannot exhaust the preparation body budget.
    # Resolve selectors only outside the writer, after the bounded inventory.
    if active_source_tools is None:
        from flowmory.memory_federation import _source_tools
        active_source_tools = _source_tools(root)
    if (not isinstance(active_source_tools, list) or len(active_source_tools) > MAX_INPUT_FILES
            or any(not isinstance(tool, str) or tool in {'', '.', '..'}
                   or Path(tool).name != tool for tool in active_source_tools)):
        raise InputsChanged('Invalid active source selector')
    total += sum(snapshot_bytes.get(tool, 0) for tool in set(active_source_tools))
    if total > MAX_INPUT_BYTES:
        raise InputsChanged('Owned federation input capacity exceeded')
    # Resolve immutable references in the outside-lock worker. At commit their
    # referencing files and every selected inode are already version-bound;
    # rereading a potentially large release JSON under the writer is unnecessary.
    receipts = [Path(name) for name, signature in sorted(entries.items())
                if Path(name).parent == Path('state/receipts/tools')
                and name.endswith('.json') and len(signature) == 6]
    selected = ([str(path) for path in _selected_versions(root, binding_receipts=receipts)]
                if selected_versions is None else selected_versions)
    if not isinstance(selected, list) or any(not isinstance(name, str) or not re.fullmatch(
            r'state/(?:federation/releases/release-[A-Za-z0-9T-]+(?:\.json|-workflow\.md|-conflicts\.md)?'
            r'|collection/releases/collection-[0-9a-f]{64}\.json'
            r'|tool-binding-plans/[0-9a-f]{64}\.json)', name) for name in selected):
        raise InputsChanged('Invalid immutable input selection')
    for path in map(Path, selected):
        visit(path, selected=True)
    from flowmory.privacy import DEFAULT_PRIVACY_RULES_PATH
    policy = DEFAULT_PRIVACY_RULES_PATH.absolute()
    try:
        info = policy.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise InputsChanged('Unsafe privacy policy input')
        policy_version = _signature(info)
    except FileNotFoundError:
        policy_version = None
    # Manual compilation consults the current collection health. The automatic
    # producer already supplies its captured collection, independent of the old
    # health record. Operational timing/counters are not semantic selectors.
    collection_gate = None
    if not collected_override:
        from flowmory.collection import _health
        health = _health(root)
        collection_gate = {key: health.get(key) for key in ('status', 'release_id')}
    return {'schema_version': 1, 'root': str(root), 'entries': entries,
            'collected_override': collected_override, 'collection_gate': collection_gate,
            'active_source_tools': active_source_tools,
            'selected_versions': selected, 'privacy_path': str(policy), 'privacy_version': policy_version}


def worker_prepare(request: dict) -> dict:
    """Fixed own-Python worker entry; all preparation is read-only."""
    from flowmory import memory_federation, source_capture
    from flowmory.federation_resolve import normalization_scope
    root = Path(request['root'])
    canonical = request['prepared_canonical']
    try:
        override = request.get('collected_override') is not None
        before = input_fingerprint(root, collected_override=override)
        source_capture.validate_canonical(root, canonical)
        with normalization_scope():
            compiled = memory_federation._compile_federation(
                root, owner_id=request.get('owner_id'), prepared_canonical=canonical,
                collected_override=request.get('collected_override'), prepare_only=True)
        if input_fingerprint(root, collected_override=override) != before:
            return {'status': 'unavailable', 'reason': 'federation_inputs_changed'}
        return {'status': 'available', 'prepared': {**compiled, 'inputs': before}}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {'status': 'unavailable', 'reason': 'federation_' + type(exc).__name__}


def prepare(root: Path, *, canonical: dict, owner_id: str | None = None,
            collected: dict | None = None) -> dict:
    from flowmory import collection, source_capture
    from flowmory.runtime_lock import guard
    from flowmory.user_scope import ensure_user_scope
    collection.validate_runtime_root(root)
    with guard(root):
        ensure_user_scope(root, owner_id=owner_id, create=False)
        for directory in (publication.STAGING, publication.RELEASES, Path('state/federation/archive')):
            os.close(publication._directory(root, directory, create=True))
    request = dict(key='federation', job='federation_prepare', root=str(root),
                   prepared_canonical=canonical, owner_id=owner_id, collected_override=collected)
    result = source_capture._read_many([request], source_timeout=COMPILE_SECONDS,
                                      deadline=time.monotonic() + COMPILE_SECONDS)['federation']
    if result.get('status') != 'available':
        raise PreparationUnavailable(result.get('reason', 'invalid_result'))
    candidate = result['prepared']
    if not isinstance(candidate.get('inputs'), dict):
        raise PreparationUnavailable('invalid_input_manifest')
    candidate['canonical'] = canonical
    if candidate.get('pending_recovery') is not None:
        candidate['recovery_batch'] = publication.prepare_pending(root, candidate['pending_recovery'])
    elif not candidate.get('unchanged'):
        replacement = candidate.get('pending_replacement')
        candidate['batch'] = publication.prepare_publication(
            root, candidate['pointer']['release_id'],
            {Path(name): text for name, text in candidate['files'].items()}, candidate['pointer'],
            owned_paths={Path(name) for name in candidate['owned_paths']},
            supersede_pending=replacement is not None, pending_inspection=replacement)
    try:
        if candidate.get('batch') is not None:
            for path, before, after in candidate['batch'].retired_links:
                signature = candidate['inputs']['entries'].get(path.as_posix())
                if signature is None:
                    continue
                if (signature[0], signature[1], signature[3], signature[4], signature[5]) != (
                        before.device, before.inode, before.size, before.modified_ns, before.changed_ns):
                    raise InputsChanged('Publication input changed before owned link retirement')
                # Our verified unlink changes only ctime/nlink, never body or
                # authority. Retain every other original fingerprint field.
                signature[5] = after.changed_ns
        if candidate.get('archives'):
            from flowmory.memory_federation import archived_claim_output
            archives = dict(archived_claim_output(claim) for claim in candidate['archives'])
            candidate['archive_batch'] = publication.prepare_data_files(root,
                {path: body.decode('utf-8') for path, body in archives.items()},
                owned_paths=set(archives))
    except BaseException:
        cleanup(root, candidate)
        raise
    return candidate


def validate_inputs(root: Path, candidate: dict) -> None:
    from flowmory.source_capture import validate_canonical
    active_source_tools = candidate['inputs'].get('active_source_tools')
    if active_source_tools is None:
        raise InputsChanged('Prepared active source selector is missing')
    validate_canonical(root, candidate['canonical'])
    if input_fingerprint(root, deadline=time.monotonic() + VALIDATION_SECONDS,
            selected_versions=candidate['inputs'].get('selected_versions'),
            active_source_tools=active_source_tools,
            collected_override=candidate['inputs'].get('collected_override', False)) != candidate['inputs']:
        raise InputsChanged('Federation inputs changed before commit')


def commit(root: Path, candidate: dict, *, inputs_checked: bool = False) -> dict:
    if not inputs_checked:
        validate_inputs(root, candidate)
    if candidate.get('lock_update') is not None:
        from flowmory.release_versions import apply_version_lock_notice
        apply_version_lock_notice(root, candidate['lock_update'])
    if candidate.get('recovery_batch') is not None:
        publication.commit_pending(root, candidate['recovery_batch'])
    elif not candidate.get('unchanged'):
        publication.commit_prepared(root, candidate['batch'])
    if candidate.get('archive_batch') is not None:
        publication.commit_data_files(root, candidate['archive_batch'])
    return candidate['result']


def cleanup(root: Path, candidate: dict | None) -> None:
    if candidate and candidate.get('archive_batch') is not None:
        publication.cleanup_data_files(root, candidate['archive_batch'])
    if candidate and candidate.get('batch') is not None:
        publication.cleanup_prepared(root, candidate['batch'])
    if candidate and candidate.get('recovery_batch') is not None:
        publication.cleanup_pending(root, candidate['recovery_batch'])
