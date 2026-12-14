"""Checked pointer-last publication with an outside-writer preparation path.

Legacy publish/recover and prepared commits use the caller's writer guard.
Prepared body work and cleanup hashes run outside any caller transaction.

Staging, promotion and recovery follow the read-view publication approach in
LLM-WorkMem's lwm/read_views.py. MIT License; Copyright (c) 2026 Xuan Guo;
see LICENSE. Flowmory retains its own paths and release-pointer schema.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from flowmory.backup import _read_snapshot_file
from flowmory.user_scope import SCOPE_PATH, ensure_user_scope

STAGING = Path("state/federation/.staging")
PENDING = STAGING / "publication-pending.json"
POINTER = Path("state/federation/release.json")
RELEASES = Path("state/federation/releases")
RELEASE_PROOF_NAME = "publication-proof.json"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _release_proof(pointer: dict, owner: str) -> tuple[Path, bytes] | None:
    release, digest = pointer.get('release_id'), pointer.get('sha256')
    if (type(pointer.get('schema_version')) is not int or pointer['schema_version'] != 1
            or not isinstance(release, str) or not _IDENTIFIER.fullmatch(release)
            or pointer.get('path') != (RELEASES / f'{release}.json').as_posix()
            or not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            or pointer.get('owner_id', owner) != owner or pointer.get('status') == 'paused'):
        return None
    return RELEASES / release / RELEASE_PROOF_NAME, _json({
        'schema_version': 1, 'owner_id': owner, 'release_id': release, 'sha256': digest,
    })


def _with_release_proof(bodies: dict[Path, bytes], pointer: dict, owner: str) -> None:
    proof = _release_proof(pointer, owner)
    if proof is not None:
        path, proof_bytes = proof
        payload = bodies.get(Path(pointer['path']))
        if payload is None or _digest(payload) != pointer['sha256']:
            raise ValueError('Publication payload does not match its pointer')
        bodies[path] = proof_bytes


def _preserve_previous_proof(root: Path, previous: bytes | None, owner: str, release_id: str) -> None:
    if previous is None:
        return
    try:
        pointer = json.loads(previous)
    except (ValueError, UnicodeError):
        return
    proof = (_release_proof(pointer, owner)
             if isinstance(pointer, dict) and pointer.get('release_id') != release_id else None)
    if proof is not None:
        path, proof_bytes = proof
        # Use the digest from the earlier durable pointer. Reading what was
        # left in its historical payload would bless unverified bytes.
        if not os.path.lexists(root / path):
            _write_bytes(root, path, proof_bytes, immutable=True)


def read_proven_release(root: Path, release_id: str, owner: str, *, allow_pending: bool = False) -> tuple[bytes, dict]:
    """Read a retained payload by its original publication/activation proof."""
    if not re.fullmatch(r'release-[A-Za-z0-9T-]+', release_id):
        raise ValueError('Invalid release identifier')
    if not allow_pending and pending(root):
        raise ValueError('Publication is pending')
    relative = RELEASES / f'{release_id}.json'
    try:
        proof = json.loads(_read_snapshot_file(
            root / RELEASES / release_id / RELEASE_PROOF_NAME, max_bytes=4096))
    except FileNotFoundError:
        proof = None
    expected = None
    if proof is not None:
        if (not isinstance(proof, dict)
                or set(proof) != {'schema_version', 'owner_id', 'release_id', 'sha256'}
                or type(proof['schema_version']) is not int or proof['schema_version'] != 1
                or proof['owner_id'] != owner or proof['release_id'] != release_id
                or not isinstance(proof['sha256'], str) or not _SHA256.fullmatch(proof['sha256'])):
            raise ValueError('Invalid historical publication proof')
        expected = proof['sha256']
    if expected is None:
        try:
            pointer = json.loads(_read_snapshot_file(root / POINTER, max_bytes=MAX_POINTER_BYTES))
            if isinstance(pointer, dict) and pointer.get('release_id') == release_id and _release_proof(pointer, owner):
                expected = pointer['sha256']
        except (OSError, ValueError):
            pass
    raw = _read_snapshot_file(root / relative, max_bytes=MAX_PENDING_BYTES)
    if expected is None:
        from flowmory.memory_federation import _restored_snapshot

        restored = _restored_snapshot(root)
        expected = (restored or {}).get('manifest', {}).get('file_hashes', {}).get(relative.as_posix())
    if expected is None or _digest(raw) != expected:
        raise ValueError('Historical release lacks a matching publication proof')
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or payload.get('release_id') != release_id
            or not isinstance(payload.get('claims'), list)):
        raise ValueError('Historical release payload is invalid')
    if payload.get('owner_id') not in (None, owner):
        raise PermissionError('Memory release belongs to a different user')
    return raw, payload


def _directory(root: Path, relative: Path, *, create: bool = False) -> int:
    """Open every ancestor without following links, including root's ancestors."""
    absolute = root.absolute()
    fd = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in (*absolute.parts[1:], *relative.parts):
            if part in {"", ".", ".."}:
                raise ValueError("Unsafe publication directory")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_target(root: Path, path: Path) -> None:
    try:
        fd = _directory(root, path.parent)
    except FileNotFoundError:
        return
    try:
        try:
            mode = os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise ValueError("Publication target must be a regular file")
    finally:
        os.close(fd)


def _read(root: Path, path: Path) -> bytes | None:
    try:
        return _read_snapshot_file(root / path)
    except FileNotFoundError:
        return None


def _write_bytes(root: Path, path: Path, data: bytes, *, immutable: bool = False) -> None:
    fd = _directory(root, path.parent, create=True)
    temporary = ".publication-" + uuid4().hex + ".tmp"
    try:
        _check_target(root, path)
        current = _read(root, path)
        if current == data:
            os.fsync(fd)
            return
        if immutable and current is not None:
            raise ValueError("Immutable publication file already has different bytes")
        output = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(output, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if immutable:
            # Unlike replace, linking the prepared inode cannot overwrite a
            # version file that appeared after the preflight check.
            os.link(temporary, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        else:
            os.replace(temporary, path.name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass
        os.close(fd)


def _allowed(name: str, release: str) -> Path:
    path = Path(name)
    if (not name or path.is_absolute() or path.as_posix() != name
            or any(part.startswith(".") or "\\" in part for part in path.parts)):
        raise ValueError("Unsafe publication path")
    if path in {Path("state/federation/claims.json"), Path("state/federation/published-view-manifest.json")}:
        return path
    if any(path.is_relative_to(folder) and path != folder for folder in (Path("wiki/read"), Path("wiki/unified"))):
        return path
    if (path.is_relative_to(RELEASES / release) and path != RELEASES / release
            or path.parent == RELEASES and path.name in {f"{release}.json", f"{release}-workflow.md", f"{release}-conflicts.md"}):
        return path
    raise ValueError("Path is outside the publication outputs")


def pending(root: Path) -> bool:
    """Read-only gate: even a malformed or unsafe journal requires recovery."""
    try:
        fd = _directory(root, PENDING.parent)
        try:
            os.stat(PENDING.name, dir_fd=fd, follow_symlinks=False)
            return True
        finally:
            os.close(fd)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True


def _owner(root: Path) -> str:
    _check_target(root, SCOPE_PATH)
    return ensure_user_scope(root)


def _validated(root: Path, journal: dict) -> tuple[dict[Path, bytes], bytes, dict]:
    if (not isinstance(journal, dict) or type(journal.get("schema_version")) is not int
            or journal["schema_version"] != 1 or journal.get("owner_id") != _owner(root)):
        raise ValueError("Publication journal owner or schema does not match")
    release = journal.get("release_id")
    if not isinstance(release, str) or not _IDENTIFIER.fullmatch(release):
        raise ValueError("Invalid publication release identifier")
    rows = journal.get("files")
    pointer_hash = journal.get("pointer_sha256")
    previous_hash = journal.get("previous_pointer_sha256")
    if (not isinstance(rows, dict) or not rows or not isinstance(pointer_hash, str) or not _SHA256.fullmatch(pointer_hash)
            or previous_hash is not None and (not isinstance(previous_hash, str) or not _SHA256.fullmatch(previous_hash))):
        raise ValueError("Invalid publication journal ledger")
    stage = STAGING / release
    prepared = {}
    for name, row in rows.items():
        path = _allowed(name, release)
        if (not isinstance(row, dict) or set(row) != {"sha256", "size"}
                or not isinstance(row["sha256"], str) or not _SHA256.fullmatch(row["sha256"])
                or type(row["size"]) is not int or row["size"] < 0):
            raise ValueError("Invalid publication file ledger")
        data = _read(root, stage / "files" / path)
        if data is None or len(data) != row["size"] or _digest(data) != row["sha256"]:
            raise ValueError("Publication staged file hash mismatch")
        _check_target(root, path)
        if path.is_relative_to(RELEASES):
            current = _read(root, path)
            if current is not None and current != data:
                raise ValueError("Immutable publication file already has different bytes")
        prepared[path] = data
    pointer_bytes = _read(root, stage / "release.json")
    if pointer_bytes is None or _digest(pointer_bytes) != pointer_hash:
        raise ValueError("Publication staged pointer hash mismatch")
    pointer = json.loads(pointer_bytes)
    if (not isinstance(pointer, dict) or pointer.get("release_id") != release
            or pointer.get("owner_id", journal["owner_id"]) != journal["owner_id"]
            or pointer.get("path") != (RELEASES / f"{release}.json").as_posix()
            or Path(pointer["path"]) not in prepared):
        raise ValueError("Publication pointer does not reference its staged release")
    _check_target(root, POINTER)
    current_pointer = _read(root, POINTER)
    if (None if current_pointer is None else _digest(current_pointer)) not in {previous_hash, pointer_hash}:
        raise ValueError("Publication pointer changed after the journaled intent")
    return prepared, pointer_bytes, pointer


def _retain_withdrawals(root: Path, pointer: dict) -> None:
    """Finish a new native withdrawal before retiring the read gate, also on retry."""
    if not pointer.get('retain_withdrawals'):
        return
    from flowmory.decision_store import AUTH, withdrawal_checkpoint
    _, payload = read_proven_release(root, pointer['release_id'], _owner(root), allow_pending=True)
    raw = withdrawal_checkpoint(root, payload['decision_guards'])
    if raw is not None:
        _write_bytes(root, AUTH, raw)


def _promote(root: Path, prepared: dict[Path, bytes], pointer_bytes: bytes) -> None:
    for path in sorted(prepared, key=lambda path: (not path.is_relative_to(RELEASES), path.as_posix())):
        if path.name != RELEASE_PROOF_NAME:
            _write_bytes(root, path, prepared[path], immutable=path.is_relative_to(RELEASES))
    _write_bytes(root, POINTER, pointer_bytes)
    for path, data in prepared.items():
        if path.name == RELEASE_PROOF_NAME:
            _write_bytes(root, path, data, immutable=True)
    _retain_withdrawals(root, json.loads(pointer_bytes))
    fd = _directory(root, PENDING.parent)
    try:
        os.unlink(PENDING.name, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def _cleanup_stage(root: Path, release: str, prepared: dict[Path, bytes], pointer_bytes: bytes) -> None:
    """Best-effort removal of checked staging members; retain unknown content."""
    stage = STAGING / release
    members = {stage / "files" / path: data for path, data in prepared.items()}
    members[stage / "release.json"] = pointer_bytes
    directories = {stage}
    for path, expected in members.items():
        directories.update(parent for parent in path.parents if parent.is_relative_to(stage))
        try:
            fd = _directory(root, path.parent)
            try:
                if _read(root, path) == expected:
                    os.unlink(path.name, dir_fd=fd)
                    os.fsync(fd)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            # The release is already committed and the read gate retired.
            # Changed, unavailable or unrelated staging data is retained.
            continue
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        try:
            fd = _directory(root, directory.parent)
            try:
                os.rmdir(directory.name, dir_fd=fd)
                os.fsync(fd)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            continue


def _intent(root: Path) -> dict:
    raw = _read(root, PENDING)
    if raw is None:
        raise ValueError("Pending publication journal is unavailable")
    return json.loads(raw)


def pending_paths(root: Path) -> set[Path]:
    """Return checked pending destinations for a writer preparing replacement."""
    if not pending(root):
        return set()
    prepared, _, _ = _validated(root, _intent(root))
    return set(prepared)


def publish(root: Path, release_id: str, files: dict[Path, str], pointer: dict,
            *, supersede_pending: bool = False, owned_paths: set[Path] | None = None) -> None:
    """Prepare every byte, journal intent, then commit aliases and pointer last.

    Supersession keeps the pending gate closed and requires a distinct release
    plus explicit replacements or withdrawal notices for every old alias.
    When supplied, owned_paths limits replacement of existing mutable outputs;
    byte-identical files and validated pending targets may be adopted safely.
    """
    previous_paths = set()
    previous_batch = None
    if pending(root):
        if not supersede_pending:
            raise ValueError("Pending publication requires writer recovery")
        previous_intent = _intent(root)
        previous_files, previous_pointer, _ = _validated(root, previous_intent)
        previous_paths = set(previous_files)
        previous_batch = previous_intent["release_id"], previous_files, previous_pointer
        if release_id == previous_intent["release_id"]:
            raise ValueError("Replacement requires a distinct staging release identifier")
    if not isinstance(release_id, str) or not _IDENTIFIER.fullmatch(release_id):
        raise ValueError("Invalid publication release identifier")
    owner = _owner(root)
    prepared = {_allowed(Path(path).as_posix(), release_id): text.encode("utf-8") for path, text in files.items()}
    _with_release_proof(prepared, pointer, owner)
    owned = None if owned_paths is None else {Path(path) for path in owned_paths} | previous_paths
    mutable = {path for path in previous_paths if not path.is_relative_to(RELEASES)}
    if not mutable.issubset(prepared):
        raise ValueError("Replacement must cover all pending mutable aliases")
    pointer_bytes = _json(pointer)
    previous_pointer = _read(root, POINTER)
    journal = {"schema_version": 1, "owner_id": owner, "release_id": release_id,
               "files": {path.as_posix(): {"sha256": _digest(data), "size": len(data)} for path, data in prepared.items()},
               "pointer_sha256": _digest(pointer_bytes),
               "previous_pointer_sha256": None if previous_pointer is None else _digest(previous_pointer)}
    # Reject unsafe destinations and immutable collisions before staging intent.
    for path, data in prepared.items():
        _check_target(root, path)
        current = _read(root, path)
        if current is not None and current != data:
            if path.is_relative_to(RELEASES):
                raise ValueError("Immutable publication file already has different bytes")
            if owned is not None and path not in owned:
                raise ValueError("Refusing to replace an unmanaged publication output")
    _check_target(root, POINTER)
    _preserve_previous_proof(root, previous_pointer, owner, release_id)
    stage = STAGING / release_id
    for path, data in prepared.items():
        _write_bytes(root, stage / "files" / path, data)
    _write_bytes(root, stage / "release.json", pointer_bytes)
    checked, checked_pointer, _ = _validated(root, journal)
    _write_bytes(root, PENDING, _json(journal))
    _promote(root, checked, checked_pointer)
    _cleanup_stage(root, release_id, checked, checked_pointer)
    if previous_batch is not None:
        _cleanup_stage(root, *previous_batch)


def recover(root: Path, validate: Callable[[dict[Path, bytes], dict], object] | None = None) -> dict | None:
    """Writer-only recovery; check bytes and current authority before promotion.

    The compiler's optional validator returns False or raises to reject stale
    authority. Rejection leaves the journal and read gate intact.
    """
    if not pending(root):
        return None
    prepared, pointer_bytes, pointer = _validated(root, _intent(root))
    # Only the owning compiler knows whether current admission, configuration
    # and withdrawal state still authorize this previously prepared product.
    if validate is not None and validate(prepared, pointer) is False:
        raise ValueError("Pending publication is no longer authorized")
    _promote(root, prepared, pointer_bytes)
    _cleanup_stage(root, pointer["release_id"], prepared, pointer_bytes)
    return pointer


# Fast normal publication separates body work from the guarded pointer commit.
# The journal and stage vocabulary stay compatible with publish/recover above.
MAX_PREPARED_FILES = 10000
MAX_POINTER_BYTES = 64 * 1024
MAX_ORPHAN_STAGES = 512
MAX_PENDING_BYTES = 256 * 1024 * 1024
MAX_JOURNAL_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class _FileVersion:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int
    links: int


@dataclass(frozen=True)
class _PreparedFile:
    path: Path
    staged: Path
    version: _FileVersion
    destination: _FileVersion | None
    identical: bool
    sha256: str


@dataclass(frozen=True)
class PreparedBatch:
    """Opaque checked stage; body bytes are never re-read by commit_prepared."""
    root: Path
    release_id: str
    owner_id: str
    files: tuple[_PreparedFile, ...]
    staged_pointer: _PreparedFile
    staged_journal: _PreparedFile
    previous_pointer: bytes | None
    pointer_bytes: bytes
    directories: tuple[tuple[Path, tuple[int, int]], ...]
    retired_links: tuple[tuple[Path, _FileVersion, _FileVersion], ...] = ()
    pending_batch: PreparedPendingBatch | None = None

    @property
    def pointer(self) -> dict:
        return json.loads(self.pointer_bytes)


@dataclass(frozen=True)
class PreparedPendingBatch:
    """Version-bound original schema-1 intent, inspected by the read worker."""
    root: Path
    release_id: str
    owner_id: str
    files: tuple[_PreparedFile, ...]
    staged_pointer: _PreparedFile
    staged_journal: _PreparedFile | None
    journal_version: _FileVersion
    journal_sha256: str
    previous_pointer: bytes | None
    pointer_bytes: bytes
    directories: tuple[tuple[Path, tuple[int, int]], ...]
    linked_destinations: tuple[_PreparedFile, ...] = ()
    retired_links: tuple = ()

    @property
    def pointer(self) -> dict:
        return json.loads(self.pointer_bytes)


@dataclass(frozen=True)
class PreparedDataBatch:
    """Owned source evidence/cache, never a second task-product authority."""
    root: Path
    stage_id: str
    owner_id: str
    files: tuple[_PreparedFile, ...]
    directories: tuple[tuple[Path, tuple[int, int]], ...]
    unchanged_files: tuple[tuple[Path, _FileVersion], ...] = ()


def _data_path(path: Path) -> Path:
    name = path.as_posix()
    if (name in {'state/collection/current.json', 'state/collection-portable.json',
                 'wiki/unified/workflow.md', 'wiki/unified/memory.md', 'wiki/unified/skills.md'}
            or re.fullmatch(r'state/collection/releases/collection-[0-9a-f]{64}\.json', name)
            or re.fullmatch(r'state/federation/archive/claim-[0-9a-f]{20}\.json', name)
            or re.fullmatch(r'state/\.native-refresh/source-progress/(?:sweep|source-(?:[0-4][0-9]{2}|50[0-9]|51[01]))\.json', name)):
        return path
    raise ValueError('Path is outside owned data outputs')


def _data_immutable(path: Path) -> bool:
    return path.parent == Path('state/collection/releases')


def _file_version_at(directory: int, name: str, *, single_link: bool = False) -> _FileVersion | None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or single_link and info.st_nlink != 1:
        raise ValueError('Prepared publication requires regular, singly linked files')
    return _FileVersion(info.st_dev, info.st_ino, info.st_size,
                        info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _file_version(root: Path, path: Path, *, single_link: bool = False) -> _FileVersion | None:
    try:
        directory = _directory(root, path.parent)
    except FileNotFoundError:
        return None
    try:
        return _file_version_at(directory, path.name, single_link=single_link)
    finally:
        os.close(directory)


def _directory_identity(root: Path, path: Path) -> tuple[int, int]:
    descriptor = _directory(root, path)
    try:
        info = os.fstat(descriptor)
        return info.st_dev, info.st_ino
    finally:
        os.close(descriptor)


def _outside_transaction() -> None:
    from flowmory.runtime_lock import RuntimeBusyError, _HELD_FDS
    if _HELD_FDS.get():
        raise RuntimeBusyError('Publication preparation and cleanup require an unguarded caller')


def _pointer_bytes(root: Path) -> bytes | None:
    try:
        return _read_snapshot_file(root / POINTER, max_bytes=MAX_POINTER_BYTES)
    except FileNotFoundError:
        return None


def _retire_orphaned_link(root: Path, path: Path, *, data_only: bool) -> tuple | None:
    """Recover an interrupted post-commit stage, never an external hardlink.

    Exactly two names must identify the same regular inode: this owned output
    and its disjoint owned stage. Discovery is bounded/outside the writer; only
    the unchanged stage name is removed under a short metadata transaction.
    Pending federation stages remain recovery evidence and are never retired.
    """
    from flowmory.runtime_lock import guard
    version = _file_version(root, path)
    if version is None or version.links == 1:
        return None
    if version.links != 2:
        raise ValueError('Prepared output has an external or ambiguous hardlink')
    owner = _owner(root)
    base = STAGING / '.data' if data_only else STAGING
    try:
        directory = _directory(root, base)
    except FileNotFoundError:
        raise ValueError('Prepared output hardlink has no owned stage') from None
    deadline = time.monotonic() + 1.0
    found = None
    try:
        with os.scandir(directory) as listing:
            for count, entry in enumerate(listing, 1):
                if count > MAX_ORPHAN_STAGES or time.monotonic() >= deadline:
                    raise ValueError('Owned orphan stage discovery budget exceeded')
                if (not _IDENTIFIER.fullmatch(entry.name)
                        or data_only and not re.fullmatch(r'data-[0-9a-f]{32}', entry.name)):
                    continue
                stage = base / entry.name
                source = (stage / 'release.json' if not data_only and path == POINTER
                          else stage / 'files' / path)
                try:
                    if _file_version(root, source) == version:
                        found = source
                        break
                except (OSError, ValueError):
                    continue
    finally:
        os.close(directory)
    if found is None:
        raise ValueError('Prepared output hardlink has no matching owned stage')
    identities = {parent: _directory_identity(root, parent)
                  for parent in (Path('.'), found.parent, path.parent)}
    with guard(root):
        if not data_only and pending(root):
            raise ValueError('Pending federation stage still requires recovery')
        if _owner(root) != owner or any(_directory_identity(root, p) != v for p, v in identities.items()):
            raise ValueError('Owned orphan stage identity changed')
        current = _file_version(root, path)
        if current is not None and current.links == 1:
            return None  # Another checked producer already retired it.
        if current != version or _file_version(root, found) != version:
            raise ValueError('Owned orphan stage or output changed')
        source_fd = _directory(root, found.parent)
        try:
            if _file_version_at(source_fd, found.name) != version:
                raise ValueError('Owned orphan stage changed before retirement')
            os.unlink(found.name, dir_fd=source_fd)
            os.fsync(source_fd)
        finally:
            os.close(source_fd)
        after = _file_version(root, path, single_link=True)
        if after is None or not _same_staged_inode(after, version):
            raise ValueError('Owned output changed while retiring its stage')
        return path, version, after


def _pending_version(value) -> _FileVersion | None:
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != set(_FileVersion.__dataclass_fields__)
            or any(type(number) is not int or number < 0 for number in value.values())):
        raise ValueError('Invalid pending file version')
    return _FileVersion(**value)


def _pending_ledger(journal: dict, owner: str) -> str:
    if (not isinstance(journal, dict) or type(journal.get('schema_version')) is not int
            or journal['schema_version'] != 1 or journal.get('owner_id') != owner
            or not isinstance(journal.get('release_id'), str)
            or not _IDENTIFIER.fullmatch(journal['release_id'])):
        raise ValueError('Publication journal owner or schema does not match')
    rows = journal.get('files')
    if not isinstance(rows, dict) or not rows or len(rows) > MAX_PREPARED_FILES:
        raise ValueError('Pending publication file capacity exceeded')
    for key in ('pointer_sha256', 'previous_pointer_sha256'):
        value = journal.get(key)
        if (value is None and key == 'previous_pointer_sha256'):
            continue
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ValueError('Invalid publication journal ledger')
    total = 0
    for name, row in rows.items():
        _allowed(name, journal['release_id'])
        if (not isinstance(row, dict) or set(row) != {'sha256', 'size'}
                or not isinstance(row['sha256'], str) or not _SHA256.fullmatch(row['sha256'])
                or type(row['size']) is not int or row['size'] < 0):
            raise ValueError('Invalid publication file ledger')
        total += row['size']
        if total > MAX_PENDING_BYTES:
            raise ValueError('Pending publication byte capacity exceeded')
    return journal['release_id']


def _read_pending_file(root: Path, path: Path, limit: int, deadline: float):
    if time.monotonic() >= deadline:
        raise ValueError('Pending publication inspection deadline exceeded')
    before = _file_version(root, path)
    if before is None or before.size > limit:
        raise ValueError('Pending publication file is missing or exceeds its bound')
    data = _read_snapshot_file(root / path, max_bytes=limit)
    if _file_version(root, path) != before or time.monotonic() >= deadline:
        raise ValueError('Pending publication file changed or inspection deadline exceeded')
    return data, before


def _pending_partner(root: Path, path: Path, version: _FileVersion, deadline: float) -> Path:
    """Find the sole other name in valid owned stages, never an external link."""
    if version.links != 2:
        raise ValueError('Pending output has an external or ambiguous hardlink')
    directory = _directory(root, STAGING)
    try:
        with os.scandir(directory) as listing:
            for count, entry in enumerate(listing, 1):
                if count > MAX_ORPHAN_STAGES or time.monotonic() >= deadline:
                    raise ValueError('Pending stage discovery budget exceeded')
                if not _IDENTIFIER.fullmatch(entry.name):
                    continue
                if path != POINTER:
                    try:
                        _allowed(path.as_posix(), entry.name)
                    except ValueError:
                        continue
                source = STAGING / entry.name / ('release.json' if path == POINTER else 'files' / path)
                try:
                    if _file_version(root, source) == version:
                        return source
                except (OSError, ValueError):
                    continue
    finally:
        os.close(directory)
    raise ValueError('Pending output hardlink has no matching owned stage')


def _pending_entry(root: Path, path: Path, staged: Path, data: bytes,
                   version: _FileVersion, deadline: float) -> dict:
    destination = _file_version(root, path)
    paired = destination == version and version.links == 2
    if version.links != 1 and not paired:
        raise ValueError('Pending stage has an external or ambiguous hardlink')
    partner = None
    if destination is not None and destination.links != 1:
        if not paired:
            partner = _pending_partner(root, path, destination, deadline)
    identical = paired
    if destination is not None and not identical and destination.size == len(data):
        current, observed = _read_pending_file(root, path, len(data), deadline)
        if observed != destination:
            raise ValueError('Pending destination changed during inspection')
        identical = current == data
    if path.is_relative_to(RELEASES) and destination is not None and not identical:
        raise ValueError('Immutable publication file already has different bytes')
    if _file_version(root, staged) != version or _file_version(root, path) != destination:
        raise ValueError('Pending stage or destination changed during inspection')
    return dict(sha256=_digest(data), size=len(data), staged=staged.as_posix(),
                stage_version=asdict(version),
                destination_version=None if destination is None else asdict(destination),
                identical=identical, linked_destination=None if partner is None else partner.as_posix())


def inspect_pending(root: Path, *, reuse_validated: dict | None = None,
                    deadline: float | None = None) -> dict | None:
    """Bounded read-only worker inspection; the returned proof is JSON-safe.

    Reuse requires the complete version-bound inspection, not unbound cached
    body bytes. Callers still validate current compiler authority and semantics.
    """
    _outside_transaction()
    if deadline is not None and (type(deadline) not in {int, float} or not math.isfinite(deadline)):
        raise ValueError('Pending inspection deadline must be finite')
    deadline = time.monotonic() + 30.0 if deadline is None else deadline
    if time.monotonic() >= deadline:
        raise ValueError('Pending publication inspection deadline exceeded')
    root = Path(root).absolute()
    if not pending(root):
        return None
    if reuse_validated is not None:
        _checked_pending(root, reuse_validated)
        if time.monotonic() >= deadline:
            raise ValueError('Pending publication inspection deadline exceeded')
        return reuse_validated
    owner = _owner(root)
    raw, journal_version = _read_pending_file(root, PENDING, MAX_JOURNAL_BYTES, deadline)
    journal = json.loads(raw)
    release = _pending_ledger(journal, owner)
    stage = STAGING / release
    intent = stage / 'intent.json'
    intent_version = _file_version(root, intent)
    journal_stage = None
    if intent_version is not None:
        intent_raw, intent_version = _read_pending_file(root, intent, MAX_JOURNAL_BYTES, deadline)
        if intent_raw != raw:
            raise ValueError('Pending journal stage does not match its intent')
        journal_stage = _pending_entry(root, PENDING, intent, raw, intent_version, deadline)
    if journal_version.links != 1 and (journal_stage is None or intent_version != journal_version):
        raise ValueError('Pending journal has an external or ambiguous hardlink')
    files, payload, headers = {}, None, {}
    for name, row in journal['files'].items():
        path = _allowed(name, release)
        staged = stage / 'files' / path
        data, version = _read_pending_file(root, staged, row['size'], deadline)
        if len(data) != row['size'] or _digest(data) != row['sha256']:
            raise ValueError('Publication staged file hash mismatch')
        files[name] = _pending_entry(root, path, staged, data, version, deadline)
        if path == RELEASES / (release + '.json'):
            try:
                decoded = json.loads(data)
                payload = decoded if isinstance(decoded, dict) else None
            except (ValueError, UnicodeError):
                pass
        if name in {'wiki/unified/workflow-memory.md', 'wiki/unified/conflicts.md'}:
            headers[name] = data.decode('utf-8')[:2048]
    pointer_bytes, pointer_version = _read_pending_file(root, stage / 'release.json', MAX_POINTER_BYTES, deadline)
    if _digest(pointer_bytes) != journal['pointer_sha256']:
        raise ValueError('Publication staged pointer hash mismatch')
    pointer = json.loads(pointer_bytes)
    if (not isinstance(pointer, dict) or pointer.get('release_id') != release
            or pointer.get('owner_id', owner) != owner
            or pointer.get('path') != (RELEASES / (release + '.json')).as_posix()
            or pointer['path'] not in files):
        raise ValueError('Publication pointer does not reference its staged release')
    pointer_meta = _pending_entry(root, POINTER, stage / 'release.json', pointer_bytes, pointer_version, deadline)
    current_pointer = _pointer_bytes(root)
    if (None if current_pointer is None else _digest(current_pointer)) not in {
            journal['previous_pointer_sha256'], journal['pointer_sha256']}:
        raise ValueError('Publication pointer changed after the journaled intent')
    paths = {PENDING, POINTER}
    for name, row in {**files, POINTER.as_posix(): pointer_meta}.items():
        paths.update((Path(name), Path(row['staged'])))
        if row['linked_destination']:
            paths.add(Path(row['linked_destination']))
    if journal_stage:
        paths.add(intent)
    parents = {parent for path in paths for parent in path.parents}
    directories = []
    for parent in sorted(parents):
        try:
            directories.append([parent.as_posix(), list(_directory_identity(root, parent))])
        except FileNotFoundError:
            pass  # A legacy crash may precede creation of a target directory.
    inspection = dict(root=str(root), owner_id=owner, release_id=release, journal=journal,
        journal_text=raw.decode('utf-8'), journal_sha256=_digest(raw), journal_version=asdict(journal_version),
        journal_stage=journal_stage, pointer=pointer, pointer_text=pointer_bytes.decode('utf-8'),
        pointer_metadata=pointer_meta, current_pointer_text=None if current_pointer is None else current_pointer.decode('utf-8'),
        files=files, payload=payload, view_headers=headers, directories=directories)
    _checked_pending(root, inspection)
    if time.monotonic() >= deadline:
        raise ValueError('Pending publication inspection deadline exceeded')
    return inspection


def _inspection_entry(path: Path, row: dict) -> _PreparedFile:
    return _PreparedFile(path, Path(row['staged']), _pending_version(row['stage_version']),
                         _pending_version(row['destination_version']), row['identical'], row['sha256'])


def _checked_pending(root: Path, inspection: dict) -> None:
    """Metadata-only recheck of an already hashed worker snapshot."""
    if (not isinstance(inspection, dict) or inspection.get('root') != str(root)
            or inspection.get('owner_id') != _owner(root)):
        raise ValueError('Pending inspection belongs to another runtime or owner')
    release = _pending_ledger(inspection['journal'], inspection['owner_id'])
    if release != inspection['release_id'] or set(inspection['files']) != set(inspection['journal']['files']):
        raise ValueError('Pending inspection ledger changed')
    if _file_version(root, PENDING) != _pending_version(inspection['journal_version']):
        raise ValueError('Pending publication intent changed')
    current = inspection['current_pointer_text']
    if _pointer_bytes(root) != (None if current is None else current.encode('utf-8')):
        raise ValueError('Pending publication pointer changed')
    for name, row in {**inspection['files'], POINTER.as_posix(): inspection['pointer_metadata']}.items():
        path = Path(name)
        if path != POINTER:
            _allowed(name, release)
            ledger = inspection['journal']['files'][name]
            if row['sha256'] != ledger['sha256'] or row['size'] != ledger['size']:
                raise ValueError('Pending inspection file ledger changed')
        expected = STAGING / release / ('release.json' if path == POINTER else 'files' / path)
        if Path(row['staged']) != expected:
            raise ValueError('Pending inspection has an unsafe staged path')
        stage_version = _pending_version(row['stage_version'])
        destination_version = _pending_version(row['destination_version'])
        partner = row.get('linked_destination')
        if (stage_version is None or stage_version.links not in {1, 2}
                or stage_version.links == 2 and stage_version != destination_version
                or destination_version is not None and destination_version.links not in {1, 2}
                or destination_version is not None and destination_version.links == 2
                and destination_version != stage_version and not partner):
            raise ValueError('Pending inspection has an unproved hardlink')
        if (_file_version(root, expected) != stage_version
                or _file_version(root, path) != destination_version):
            raise ValueError('Pending stage or destination changed')
        if partner:
            parts = Path(partner).parts
            if (not Path(partner).is_relative_to(STAGING) or len(parts) <= len(STAGING.parts)
                    or not _IDENTIFIER.fullmatch(parts[len(STAGING.parts)])):
                raise ValueError('Unsafe pending hardlink partner')
            other_release = parts[len(STAGING.parts)]
            partner_path = STAGING / other_release / ('release.json' if path == POINTER else 'files' / path)
            if Path(partner) != partner_path:
                raise ValueError('Unsafe pending hardlink partner')
            if path != POINTER:
                _allowed(path.as_posix(), other_release)
            if destination_version is None or destination_version.links != 2 or _file_version(root, partner_path) != destination_version:
                raise ValueError('Pending linked destination changed')
    row = inspection['journal_stage']
    if row and _file_version(root, STAGING / release / 'intent.json') != _pending_version(row['stage_version']):
        raise ValueError('Pending journal stage changed')
    for name, identity in inspection['directories']:
        if _directory_identity(root, Path(name)) != tuple(identity):
            raise ValueError('Pending publication directory changed')


def prepare_pending(root: Path, inspection: dict) -> PreparedPendingBatch:
    """Bind a worker-validated original intent without rehashing its bodies."""
    _outside_transaction()
    root = Path(root).absolute()
    _checked_pending(root, inspection)
    entries = tuple(_inspection_entry(Path(name), row) for name, row in inspection['files'].items())
    pointer = _inspection_entry(POINTER, inspection['pointer_metadata'])
    journal = None if inspection['journal_stage'] is None else _inspection_entry(PENDING, inspection['journal_stage'])
    linked = []
    for entry, row in [(entry, inspection['files'][entry.path.as_posix()]) for entry in entries] + [
            (pointer, inspection['pointer_metadata'])]:
        if row.get('linked_destination'):
            linked.append(_PreparedFile(entry.path, Path(row['linked_destination']),
                entry.destination, entry.destination, True, row['sha256']))
    parents = {Path('.')}
    for entry in (*entries, pointer, *linked, *((journal,) if journal else ())):
        for path in (entry.path, entry.staged):
            descriptor = _directory(root, path.parent, create=True)
            os.close(descriptor)
            parents.update(path.parents)
    _checked_pending(root, inspection)
    return PreparedPendingBatch(root, inspection['release_id'], inspection['owner_id'], entries, pointer, journal,
        _pending_version(inspection['journal_version']), inspection['journal_sha256'],
        None if inspection['current_pointer_text'] is None else inspection['current_pointer_text'].encode('utf-8'),
        inspection['pointer_text'].encode('utf-8'),
        tuple((path, _directory_identity(root, path)) for path in sorted(parents)), tuple(linked))


def _check_pending_batch(root: Path, batch: PreparedPendingBatch) -> None:
    if root != batch.root or _owner(root) != batch.owner_id:
        raise ValueError('Pending publication runtime or owner changed')
    if (_file_version(root, PENDING) != batch.journal_version
            or _pointer_bytes(root) != batch.previous_pointer):
        raise ValueError('Pending publication pointer or intent changed')
    for path, identity in batch.directories:
        if _directory_identity(root, path) != identity:
            raise ValueError('Pending publication directory changed')
    for entry in (*batch.files, batch.staged_pointer, *batch.linked_destinations,
                  *((batch.staged_journal,) if batch.staged_journal else ())):
        if (_file_version(root, entry.staged) != entry.version
                or _file_version(root, entry.path) != entry.destination):
            raise ValueError('Pending stage or destination changed')


def _writer_required(root: Path) -> None:
    from flowmory.runtime_lock import RuntimeBusyError, _HELD_FDS, _READ_ONLY_HELD
    if str(root) not in _HELD_FDS.get() or str(root) in _READ_ONLY_HELD.get():
        raise RuntimeBusyError('Prepared publication commit requires the runtime writer guard')


def commit_pending(root: Path, batch: PreparedPendingBatch) -> dict:
    """Finish the checked original journal with inode work and pointer last."""
    root = Path(root).absolute()
    _writer_required(root)
    _check_pending_batch(root, batch)
    linked = {entry.path: entry for entry in batch.linked_destinations}
    _promote_prepared_release(root, batch.files, batch.staged_pointer, linked)
    _retain_withdrawals(root, batch.pointer)
    descriptor = _directory(root, PENDING.parent)
    try:
        os.unlink(PENDING.name, dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return batch.pointer


def cleanup_pending(root: Path, batch: PreparedPendingBatch) -> None:
    """Retire only checked original staging members after the gate is closed."""
    entries = (*batch.files, batch.staged_pointer, *((batch.staged_journal,) if batch.staged_journal else ()))
    _cleanup_prepared_files(root, batch.root, batch.owner_id, STAGING / batch.release_id,
                            entries, batch.directories)


def prepare_publication(root: Path, release_id: str, files: dict[Path, str], pointer: dict,
                        *, owned_paths: set[Path] | None = None,
                        supersede_pending: bool = False,
                        pending_inspection: dict | None = None) -> PreparedBatch:
    """Validate and fsync full bodies outside the runtime writer transaction.

    Existing pending journals use the original checked recovery/supersession
    path. This normal fast path never alters their intent or staging members.
    """
    _outside_transaction()
    root = Path(root).absolute()
    old_pending = None
    if pending(root):
        if not supersede_pending or pending_inspection is None:
            raise ValueError('Pending publication requires legacy recovery or supersession')
        old_pending = prepare_pending(root, pending_inspection)
        if release_id == old_pending.release_id:
            raise ValueError('Replacement requires a distinct staging release identifier')
    elif pending_inspection is not None:
        raise ValueError('Pending publication intent changed before supersession')
    if not isinstance(release_id, str) or not _IDENTIFIER.fullmatch(release_id):
        raise ValueError('Invalid publication release identifier')
    if not isinstance(files, dict) or not files or len(files) > MAX_PREPARED_FILES:
        raise ValueError('Invalid prepared publication file inventory')
    bodies = {_allowed(Path(path).as_posix(), release_id): text.encode('utf-8')
              for path, text in files.items()}
    old_paths = set() if old_pending is None else {entry.path for entry in old_pending.files}
    if not {path for path in old_paths if not path.is_relative_to(RELEASES)}.issubset(bodies):
        raise ValueError('Replacement must cover all pending mutable aliases')
    owner = _owner(root)
    _with_release_proof(bodies, pointer, owner)
    if len(bodies) > MAX_PREPARED_FILES or sum(len(data) for data in bodies.values()) > MAX_PENDING_BYTES:
        raise ValueError('Prepared publication byte capacity exceeded')
    retired_links = []
    retired = None if old_pending else _retire_orphaned_link(root, POINTER, data_only=False)
    if retired:
        retired_links.append(retired)
    owned = None if owned_paths is None else {Path(path) for path in owned_paths} | old_paths
    pointer_bytes = _json(pointer)
    if len(pointer_bytes) > MAX_POINTER_BYTES:
        raise ValueError('Prepared publication pointer exceeds its metadata bound')
    previous_pointer = _pointer_bytes(root)
    previous_version = _file_version(root, POINTER, single_link=old_pending is None)
    destinations = {}
    identical = {}
    # Validate every destination before writing any stage file.
    for path, data in bodies.items():
        retired = None if old_pending else _retire_orphaned_link(root, path, data_only=False)
        if retired:
            retired_links.append(retired)
        version = _file_version(root, path, single_link=old_pending is None or path not in old_paths)
        current = _read(root, path)
        if version != _file_version(root, path, single_link=old_pending is None or path not in old_paths):
            raise ValueError('Publication destination changed during preparation')
        if current is not None and current != data:
            if path.is_relative_to(RELEASES):
                raise ValueError('Immutable publication file already has different bytes')
            if owned is not None and path not in owned:
                raise ValueError('Refusing to replace an unmanaged publication output')
        destinations[path] = version
        identical[path] = current == data
    stage = STAGING / release_id
    journal = {'schema_version': 1, 'owner_id': owner, 'release_id': release_id,
               'files': {path.as_posix(): {'sha256': _digest(data), 'size': len(data)}
                         for path, data in bodies.items()},
               'pointer_sha256': _digest(pointer_bytes),
               'previous_pointer_sha256': None if previous_pointer is None else _digest(previous_pointer)}
    journal_bytes = _json(journal)
    if len(journal_bytes) > MAX_JOURNAL_BYTES:
        raise ValueError('Prepared publication journal capacity exceeded')
    staged_bodies = {stage / 'files' / path: data for path, data in bodies.items()}
    staged_bodies[stage / 'release.json'] = pointer_bytes
    staged_bodies[stage / 'intent.json'] = journal_bytes
    # Destinations and all ancestor directories are bound before commit; commit
    # performs no directory creation or full body read/copy.
    parents = {Path('.')}
    for path in (*bodies, POINTER, PENDING, *staged_bodies):
        descriptor = _directory(root, path.parent, create=True)
        os.close(descriptor)
        parents.update(parent for parent in path.parents if parent != Path('.'))
    directories = tuple((path, _directory_identity(root, path)) for path in sorted(parents))
    known_stage = []
    try:
        for path, data in staged_bodies.items():
            _file_version(root, path, single_link=True)
            _write_bytes(root, path, data, immutable=True)
            version = _file_version(root, path, single_link=True)
            if version is None:
                raise ValueError('Prepared publication stage is missing')
            known_stage.append(_PreparedFile(path, path, version, None, False, _digest(data)))
        # Reuse the original journal validator for full staged hashes, pointer
        # identity, immutable collisions and owner. Nothing is journaled yet.
        checked, checked_pointer, _ = _validated(root, journal)
        if checked_pointer != pointer_bytes or checked != bodies:
            raise ValueError('Prepared publication bodies do not match their validated stage')
        expected_stage = {entry.staged: entry.version for entry in known_stage}
        entries = []
        for path in bodies:
            if _file_version(root, path) != destinations[path]:
                raise ValueError('Publication destination changed during preparation')
            staged = stage / 'files' / path
            version = _file_version(root, staged, single_link=True)
            if version is None or version != expected_stage[staged]:
                raise ValueError('Prepared publication stage changed during validation')
            entries.append(_PreparedFile(path, staged, version, destinations[path], identical[path],
                                         journal['files'][path.as_posix()]['sha256']))
        if old_pending:
            _check_pending_batch(root, old_pending)
        if (_pointer_bytes(root) != previous_pointer
                or _file_version(root, POINTER) != previous_version
                or old_pending is None and pending(root)):
            raise ValueError('Publication pointer or pending intent changed during preparation')
        staged_pointer = stage / 'release.json'
        staged_journal = stage / 'intent.json'
        if _read(root, staged_journal) != staged_bodies[staged_journal]:
            raise ValueError('Prepared journal stage differs from its validated intent')
        pointer_version = _file_version(root, staged_pointer, single_link=True)
        journal_version = _file_version(root, staged_journal, single_link=True)
        if (pointer_version is None or journal_version is None
                or pointer_version != expected_stage[staged_pointer]
                or journal_version != expected_stage[staged_journal]):
            raise ValueError('Prepared publication metadata changed during validation')
        return PreparedBatch(root, release_id, owner, tuple(entries),
            _PreparedFile(POINTER, staged_pointer, pointer_version, previous_version,
                          previous_pointer == pointer_bytes, _digest(pointer_bytes)),
            _PreparedFile(PENDING, staged_journal, journal_version,
                          None if old_pending is None else old_pending.journal_version, False,
                          _digest(staged_bodies[staged_journal])),
            previous_pointer, pointer_bytes, directories, tuple(retired_links), old_pending)
    except BaseException:
        try:
            _cleanup_prepared_files(root, root, owner, stage, tuple(known_stage), directories,
                unreferenced_pending=None if old_pending is None else old_pending.journal_version)
        except (OSError, ValueError, TimeoutError):
            pass
        raise


def _same_staged_inode(version: _FileVersion, expected: _FileVersion) -> bool:
    # Creating our temporary hardlink changes ctime/nlink, never body identity.
    return (version.device, version.inode, version.size, version.modified_ns) == (
        expected.device, expected.inode, expected.size, expected.modified_ns)


def _promote_prepared_file(root: Path, entry: _PreparedFile, *, immutable: bool,
                           linked_destination: _PreparedFile | None = None) -> None:
    if entry.identical:
        return
    source = _directory(root, entry.staged.parent)
    destination = _directory(root, entry.path.parent)
    temporary = '.publication-' + uuid4().hex + '.tmp'
    linked = False
    def check_destination():
        current = _file_version_at(destination, entry.path.name, single_link=linked_destination is None)
        if current != entry.destination:
            raise ValueError('Publication destination changed before promotion')
        if linked_destination is not None and (
                current is None or current.links != 2 or current != linked_destination.version
                or _file_version(root, linked_destination.staged) != current):
            raise ValueError('Pending destination hardlink partner changed')
    try:
        if _file_version_at(source, entry.staged.name, single_link=True) != entry.version:
            raise ValueError('Prepared publication stage changed before promotion')
        check_destination()
        os.link(entry.staged.name, temporary, src_dir_fd=source, dst_dir_fd=destination,
                follow_symlinks=False)
        linked = True
        installed = _file_version_at(destination, temporary)
        if installed is None or installed.links != 2 or not _same_staged_inode(installed, entry.version):
            raise ValueError('Prepared stage changed while linking its publication inode')
        check_destination()
        if immutable:
            os.link(temporary, entry.path.name, src_dir_fd=destination, dst_dir_fd=destination,
                    follow_symlinks=False)
        else:
            os.replace(temporary, entry.path.name, src_dir_fd=destination, dst_dir_fd=destination)
        os.fsync(destination)
    finally:
        if linked:
            try:
                os.unlink(temporary, dir_fd=destination)
            except FileNotFoundError:
                pass
        os.close(destination)
        os.close(source)


def _promote_prepared_release(root: Path, files, pointer, linked) -> None:
    for entry in sorted(files, key=lambda entry: (not entry.path.is_relative_to(RELEASES), entry.path.as_posix())):
        if entry.path.name != RELEASE_PROOF_NAME:
            _promote_prepared_file(root, entry, immutable=entry.path.is_relative_to(RELEASES),
                                   linked_destination=linked.get(entry.path))
    _promote_prepared_file(root, pointer, immutable=False, linked_destination=linked.get(POINTER))
    for entry in files:
        if entry.path.name == RELEASE_PROOF_NAME:
            _promote_prepared_file(root, entry, immutable=True, linked_destination=linked.get(entry.path))


def commit_prepared(root: Path, batch: PreparedBatch) -> None:
    """Commit checked inodes under the caller's writer guard, pointer last.

    The owning producer must also recheck its source/authorization generation.
    This boundary checks publication identity and filesystem versions only.
    """
    from flowmory.runtime_lock import RuntimeBusyError, _HELD_FDS, _READ_ONLY_HELD
    root = Path(root).absolute()
    if root != batch.root:
        raise ValueError('Prepared publication belongs to another runtime')
    key = str(root)
    if key not in _HELD_FDS.get() or key in _READ_ONLY_HELD.get():
        raise RuntimeBusyError('Prepared publication commit requires the runtime writer guard')
    if _owner(root) != batch.owner_id:
        raise ValueError('Prepared publication owner changed')
    if batch.pending_batch is not None:
        _check_pending_batch(root, batch.pending_batch)
    if ((batch.pending_batch is None and pending(root))
            or _pointer_bytes(root) != batch.previous_pointer):
        raise ValueError('Publication pointer or pending intent changed after preparation')
    for path, identity in batch.directories:
        if _directory_identity(root, path) != identity:
            raise ValueError('Prepared publication directory changed')
    entries = (*batch.files, batch.staged_pointer, batch.staged_journal)
    for entry in entries:
        if _file_version(root, entry.staged, single_link=True) != entry.version:
            raise ValueError('Prepared publication stage changed')
        if _file_version(root, entry.path, single_link=batch.pending_batch is None) != entry.destination:
            raise ValueError('Prepared publication destination changed')
    # Journal installation opens the existing read gate. All promoted body
    # inodes retain their checked staging names until that journal is retired.
    linked = {}
    if batch.pending_batch is not None:
        old = batch.pending_batch
        linked.update((entry.path, entry) for entry in old.linked_destinations)
        for entry in (*old.files, old.staged_pointer, *((old.staged_journal,) if old.staged_journal else ())):
            if entry.destination is not None and entry.destination.links == 2 and entry.destination == entry.version:
                linked[entry.path] = entry
    _preserve_previous_proof(root, batch.previous_pointer, batch.owner_id, batch.release_id)
    _promote_prepared_file(root, batch.staged_journal, immutable=batch.pending_batch is None,
                           linked_destination=linked.get(PENDING))
    _promote_prepared_release(root, batch.files, batch.staged_pointer, linked)
    _retain_withdrawals(root, batch.pointer)
    descriptor = _directory(root, PENDING.parent)
    try:
        os.unlink(PENDING.name, dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prepare_data_files(root: Path, files: dict[Path, str], *,
                       owned_paths: set[Path]) -> PreparedDataBatch:
    """Stage exact owned evidence/cache paths without changing publication intent.

    Collection versions are immutable and its source pointer is promoted last.
    These are not default task-context aliases, so they keep their prior failure
    semantics without extending the federation journal or recovery protocol.
    """
    from flowmory.collection import validate_runtime_root
    _outside_transaction()
    root = Path(root).absolute()
    if not isinstance(files, dict) or not files or len(files) > MAX_PREPARED_FILES:
        raise ValueError('Invalid prepared data output inventory')
    bodies = {_data_path(Path(path)): text.encode('utf-8') for path, text in files.items()}
    validate_runtime_root(root)
    owner = _owner(root)
    owned = {Path(path) for path in owned_paths}
    destinations, identical = {}, {}
    for path, data in bodies.items():
        _retire_orphaned_link(root, path, data_only=True)
        version = _file_version(root, path, single_link=True)
        # A different size already proves inequality. Do not read an arbitrary
        # old body merely to replace a known managed output.
        current = (_read_snapshot_file(root / path, max_bytes=len(data))
                   if version is not None and version.size == len(data) else None)
        if _file_version(root, path, single_link=True) != version:
            raise ValueError('Owned data destination changed during preparation')
        same = current == data
        if version is not None and not same:
            if _data_immutable(path):
                raise ValueError('Immutable collection evidence already has different bytes')
            if path not in owned:
                raise ValueError('Refusing to replace an unmanaged data output')
        destinations[path], identical[path] = version, same
    stage_id = 'data-' + uuid4().hex
    # No valid federation journal release can select this hidden namespace.
    stage = STAGING / '.data' / stage_id
    parents = {Path('.')}
    entries = []
    directory_versions = ()
    unchanged = tuple((path, destinations[path]) for path in bodies if identical[path])
    try:
        for path in bodies:
            locations = [path]
            if not identical[path]:
                locations.append(stage / 'files' / path)
            for location in locations:
                descriptor = _directory(root, location.parent, create=True)
                os.close(descriptor)
                parents.update(location.parents)
        directory_versions = tuple((path, _directory_identity(root, path)) for path in sorted(parents))
        for path, data in bodies.items():
            if identical[path]:
                continue  # Bind its version, without rewriting/fsyncing the same body.
            staged = stage / 'files' / path
            _write_bytes(root, staged, data, immutable=True)
            version = _file_version(root, staged, single_link=True)
            if version is None:
                raise ValueError('Prepared data stage is missing')
            entry = _PreparedFile(path, staged, version, destinations[path], False, _digest(data))
            entries.append(entry)
            if (_read_snapshot_file(root / staged, max_bytes=len(data)) != data
                    or _file_version(root, staged, single_link=True) != version):
                raise ValueError('Prepared data stage differs from its intended bytes')
            if _file_version(root, path, single_link=True) != destinations[path]:
                raise ValueError('Owned data destination changed during preparation')
        if _owner(root) != owner:
            raise ValueError('Prepared data owner changed')
        return PreparedDataBatch(root, stage_id, owner, tuple(entries), directory_versions, unchanged)
    except BaseException:
        # Never delete changed/unknown files after a failed stage. Known inode
        # versions with matching intended hashes can be safely reclaimed.
        try:
            cleanup_data_files(root, PreparedDataBatch(root, stage_id, owner, tuple(entries), directory_versions))
        except (OSError, ValueError, TimeoutError):
            pass
        raise


def commit_data_files(root: Path, batch: PreparedDataBatch) -> None:
    """Promote checked data inodes; caller retains the runtime writer."""
    from flowmory.runtime_lock import RuntimeBusyError, _HELD_FDS, _READ_ONLY_HELD
    root = Path(root).absolute()
    if root != batch.root:
        raise ValueError('Prepared data belongs to another runtime')
    if str(root) not in _HELD_FDS.get() or str(root) in _READ_ONLY_HELD.get():
        raise RuntimeBusyError('Prepared data commit requires the runtime writer guard')
    if _owner(root) != batch.owner_id:
        raise ValueError('Prepared data owner changed')
    for path, identity in batch.directories:
        if _directory_identity(root, path) != identity:
            raise ValueError('Prepared data directory changed')
    for path, version in batch.unchanged_files:
        _data_path(path)
        if _file_version(root, path, single_link=True) != version:
            raise ValueError('Unchanged data output changed after preparation')
    for entry in batch.files:
        _data_path(entry.path)
        if (_file_version(root, entry.staged, single_link=True) != entry.version
                or _file_version(root, entry.path, single_link=True) != entry.destination):
            raise ValueError('Prepared data stage or destination changed')
    for entry in sorted(batch.files, key=lambda item: (
            item.path in {Path('state/collection/current.json'), Path('state/.native-refresh/source-progress/sweep.json')},
            not _data_immutable(item.path), item.path.as_posix())):
        _promote_prepared_file(root, entry, immutable=_data_immutable(entry.path))


def cleanup_data_files(root: Path, batch: PreparedDataBatch) -> None:
    """Remove only this producer's verified private data stage."""
    _cleanup_prepared_files(root, batch.root, batch.owner_id, STAGING / '.data' / batch.stage_id,
                            batch.files, batch.directories, preserve_pending=False)


def cleanup_prepared(root: Path, batch: PreparedBatch) -> None:
    """Hash outside the writer; unlink owned stage members in short transactions."""
    _cleanup_prepared_files(root, batch.root, batch.owner_id, STAGING / batch.release_id,
        (*batch.files, batch.staged_pointer, batch.staged_journal), batch.directories,
        unreferenced_pending=None if batch.pending_batch is None else batch.pending_batch.journal_version)
    if batch.pending_batch is not None:
        cleanup_pending(root, batch.pending_batch)


def _cleanup_prepared_files(root: Path, expected_root: Path, owner_id: str, stage: Path,
                            files: tuple[_PreparedFile, ...], directory_versions, *,
                            preserve_pending: bool = True,
                            unreferenced_pending: _FileVersion | None = None) -> None:
    from flowmory.runtime_lock import guard
    _outside_transaction()
    root = Path(root).absolute()
    if root != expected_root:
        raise ValueError('Prepared publication belongs to another runtime')
    def recovery_needs_stage():
        if not preserve_pending or not pending(root):
            return False
        # Only a distinct replacement stage may be discarded while the exact
        # original intent remains active. A new/unknown intent retains sources.
        if unreferenced_pending is None:
            return True
        try:
            return _file_version(root, PENDING) != unreferenced_pending
        except (OSError, ValueError):
            return True
    if recovery_needs_stage():
        return  # Interrupted publication still needs every staged recovery body.
    expected_directories = dict(directory_versions)
    def owned_directory(path):
        try:
            return _directory_identity(root, path) == expected_directories.get(path)
        except (OSError, ValueError):
            return False
    try:
        if _owner(root) != owner_id:
            return
    except (OSError, ValueError):
        return
    if not owned_directory(stage):
        return
    directories = {stage} | {path for path in expected_directories if path.is_relative_to(stage)}
    for entry in files:
        directories.update(parent for parent in entry.staged.parents if parent.is_relative_to(stage))
        try:
            if not all(owned_directory(parent) for parent in entry.staged.parents):
                continue
            descriptor = _directory(root, entry.staged.parent)
            try:
                version = _file_version_at(descriptor, entry.staged.name)
                if version is None or not _same_staged_inode(version, entry.version):
                    continue
                data = _read(root, entry.staged)
                if data is not None and _digest(data) == entry.sha256:
                    # A legacy writer can reuse this release's stage. Recheck
                    # its read gate under the writer before removing any source
                    # that an interrupted publication may need for recovery.
                    with guard(root):
                        if recovery_needs_stage() or _owner(root) != owner_id:
                            return
                        if (all(owned_directory(parent) for parent in entry.staged.parents)
                                and _file_version_at(descriptor, entry.staged.name) == version):
                            os.unlink(entry.staged.name, dir_fd=descriptor)
                            os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except (OSError, ValueError, TimeoutError):
            continue
    for directory in sorted(directories, key=lambda value: len(value.parts), reverse=True):
        try:
            with guard(root):
                if recovery_needs_stage() or _owner(root) != owner_id:
                    return
                if not owned_directory(directory) or not owned_directory(directory.parent):
                    continue
                descriptor = _directory(root, directory.parent)
                try:
                    os.rmdir(directory.name, dir_fd=descriptor)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except (OSError, ValueError, TimeoutError):
            continue
