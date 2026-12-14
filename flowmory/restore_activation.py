"""Journaled local activation: recover interrupted directory swaps before serving APIs.

The gateway serializes requests through guard(). Other processes that write the
runtime must be stopped during activation. Each rename is atomic; the journal
makes the multi-directory operation recoverable after a process restart.
"""
import json
import hashlib
import os
import re
import shutil
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from flowmory import backup
from flowmory.user_scope import SCOPE_PATH, ensure_user_scope

_JOURNAL = ".restore-transaction.json"
_JOB_FILE = "job.json"
_JOB_ID = re.compile(r"rst_[0-9a-f]{16}")
_ITEMS = (*backup.SAFE_DIRS, backup.MANIFEST_FILENAME)
_LOCAL_STATE = (
    "state/decision-confirm.key", "state/decision-authority.json", "state/decisions-v1.json",
    "state/wallet-auth.json", "state/webauth.json", str(SCOPE_PATH),
    "state/demo-config.json", "state/local-withdrawn-ledger.json",
    "state/auto-backup-policy.json", "state/auto-backup-status.json",
    "state/schedule-policy.json", "state/weekly-quality",
    "state/workspace-sharing.json", "state/project-sync-ledger.json",
    "state/collection", "state/vaults", "state/vault",
)


class RestoreActivationError(OSError):
    """Activation failed; the journal protects original data until rollback completes."""


class RestoreCommitUncertainError(RestoreActivationError):
    """Files were swapped, but the commit's durability could not be confirmed."""


class RestoreWithdrawalConflict(ValueError):
    """The snapshot may restore evidence withdrawn on this machine."""


def _claim_uses_withdrawn(claim, forgotten, paused, path_is_excluded):
    if not isinstance(claim, dict):
        return False
    eids = set(claim.get("evidence_ids") or []) | set(claim.get("counterevidence_ids") or [])
    for inp in claim.get("publication_inputs") or []:
        if isinstance(inp, dict):
            eids.update(inp.get("evidence_ids") or [])
            eids.update(inp.get("counterevidence_ids") or [])
    for prov_key in ("provenance", "support_provenance", "superseded_provenance"):
        for p in claim.get(prov_key) or []:
            if isinstance(p, dict) and p.get("event_id"):
                eids.add(str(p["event_id"]))
    if eids & forgotten:
        return True
    scope = claim.get("scope")
    if isinstance(scope, list) and any(p in paused for p in scope):
        return True
    if claim.get("project_id") in paused:
        return True
    if path_is_excluded(claim.get("source_path")):
        return True
    if any(path_is_excluded(ep) for ep in (claim.get("evidence") or [])):
        return True
    if any(
        isinstance(p, dict) and path_is_excluded(p.get("source_path"))
        for prov_key in ("provenance", "support_provenance", "superseded_provenance")
        for p in (claim.get(prov_key) or [])
    ):
        return True
    return False


def check_withdrawn_evidence(root, manifest, staged=None):
    """Pause activation on corrupt withdrawal ledger; verify evidence dependencies and return derived views to quarantine."""
    from flowmory import project_id
    from flowmory.memory_federation import _filter_collection_items, _filter_withdrawals

    try:
        excluded, forgotten, paused = backup._withdrawal_boundaries(root)
        revoked = project_id.revoked_workspace_bindings(root)
        approved = project_id.active_workspace_bindings(root) if revoked else {}
    except (OSError, ValueError) as exc:
        raise RestoreWithdrawalConflict(
            "Local withdrawal ledger exists but cannot be verified; activation paused"
        ) from exc
    ledger_restricted = bool(excluded or forgotten or paused)
    if not (ledger_restricted or revoked):
        return []

    def path_is_excluded(value):
        return backup._path_withdrawn(root, value, excluded)

    quarantined_derived = []
    for rel, digest in manifest["file_hashes"].items():
        path = Path(rel)
        if path_is_excluded(rel) or (rel.startswith("raw/events/") and path.stem in forgotten):
            raise RestoreWithdrawalConflict("Snapshot contains locally withdrawn evidence")
        if revoked and backup._opaque_legacy_capture(rel):
            if staged is None:
                raise RestoreWithdrawalConflict("Snapshot native captures cannot be verified under current workspace policy")
            quarantined_derived.append(rel)
            continue
        staged_file = (staged / path) if staged is not None else None
        if staged_file is not None and staged_file.is_file() and not staged_file.is_symlink():
            if rel == "state/collection-portable.json":
                try:
                    portable = json.loads(backup._read_snapshot_file(staged_file))
                    items = portable["items"]
                    safe = _filter_collection_items(root, portable)["items"]
                    if not isinstance(items, list) or len(safe) != len(items):
                        raise RestoreWithdrawalConflict("Snapshot collection contains locally withdrawn evidence")
                except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
                    raise RestoreWithdrawalConflict("Snapshot collection cannot be restored under current withdrawal policy") from exc
            elif rel.startswith("raw/events/") and rel.endswith(".json"):
                try:
                    ev = json.loads(backup._read_snapshot_file(staged_file, max_bytes=256 * 1024))
                except (OSError, ValueError) as exc:
                    raise RestoreWithdrawalConflict("Snapshot event cannot be verified against withdrawal ledger") from exc
                if (not isinstance(ev, dict) or backup._event_withdrawn(root, path, ev, excluded, forgotten, paused)
                        or project_id.workspace_path_is_revoked(ev.get("project_path"), revoked, approved,
                                                               evidence_project=ev.get("project_id"),
                                                               resolve_alias=False)):
                    raise RestoreWithdrawalConflict("Snapshot contains locally withdrawn or unverified evidence")
            elif rel.startswith("state/") and ("candidates/" in rel) and rel.endswith(".json"):
                try:
                    cand = json.loads(staged_file.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise RestoreWithdrawalConflict("Snapshot candidate cannot be verified against withdrawal ledger") from exc
                if isinstance(cand, dict):
                    eids = set(str(x) for x in (cand.get("evidence_ids") or [])) | set(
                        str(x) for x in (cand.get("counterevidence_ids") or [])
                    )
                    scope = cand.get("scope")
                    scopes = set(str(x) for x in scope) if isinstance(scope, list) else ({str(scope)} if scope else set())
                    if cand.get("project_id"):
                        scopes.add(str(cand["project_id"]))
                    if (eids & forgotten) or (scopes & paused):
                        raise RestoreWithdrawalConflict("Snapshot candidate depends on locally withdrawn evidence")
            elif rel == "state/federation/claims.json" or (
                rel.startswith("state/federation/releases/") and rel.endswith(".json")
            ):
                try:
                    rel_payload = json.loads(staged_file.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise RestoreWithdrawalConflict("Snapshot federation release cannot be verified") from exc
                claims = rel_payload.get("claims") if isinstance(rel_payload, dict) else None
                if not isinstance(claims, list) or any(
                    _claim_uses_withdrawn(c, forgotten, paused, path_is_excluded) for c in claims
                ):
                    raise RestoreWithdrawalConflict("Snapshot federation claims depend on locally withdrawn evidence")
                if revoked:
                    permitted = _filter_withdrawals(root, rel_payload, evidence_root=staged)
                    if any(permitted.get(field) != rel_payload.get(field) for field in (
                            "claims", "central_contract", "canonical_source_selection",
                    )):
                        raise RestoreWithdrawalConflict("Snapshot federation claims depend on a stopped workspace")
            elif rel.startswith("wiki/global/") and rel.endswith(".md"):
                try:
                    content = staged_file.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    raise RestoreWithdrawalConflict("Snapshot global wiki page cannot be verified") from exc
                eids = set()
                m = re.search(r"^event_ids:[ \t]*\[([^\]]*)\][ \t]*$", content, re.MULTILINE)
                if m:
                    eids.update(val.strip().strip("'\"") for val in m.group(1).split(",") if val.strip())
                for line in content.splitlines():
                    if line.lstrip().startswith("- "):
                        for em in re.finditer(r"`([^`]+)`", line):
                            eids.add(em.group(1).strip())
                if eids & forgotten:
                    raise RestoreWithdrawalConflict("Snapshot global wiki page depends on locally withdrawn evidence")

        derived = rel.startswith("state/federation/") or rel in backup._OPAQUE_WIKI_PAGES or rel.startswith(backup._OPAQUE_WIKI)
        if derived or (ledger_restricted and rel.startswith("wiki/")):
            try:
                active = backup._read_snapshot_file(root / path)
            except (OSError, ValueError):
                active = None
            if active is None or hashlib.sha256(active).hexdigest() != digest:
                if staged is None:
                    raise RestoreWithdrawalConflict(
                        "Snapshot contains derived views that may restore locally withdrawn evidence"
                    )
                if rel.startswith("wiki/") or (rel.startswith("state/federation/releases/") and rel.endswith(".md")):
                    quarantined_derived.append(rel)
    return quarantined_derived


def _safe(root, path):
    if path.is_symlink() or path.resolve() != root / path.relative_to(root):
        raise ValueError("Restore transaction path is unsafe")
    return path


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, value):
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _transaction_dir(root, job_id, *, create=False):
    root = root.resolve()
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid restore job")
    transactions = _safe(root, root / ".restore-transactions")
    transaction = _safe(root, transactions / job_id)
    if create:
        transactions.mkdir(exist_ok=True, mode=0o700)
        transactions.chmod(0o700)
        transaction.mkdir(exist_ok=True, mode=0o700)
        transaction.chmod(0o700)
        _sync_directory(transactions)
        _sync_directory(root)
    return transaction


def save_job(root, job):
    """Durably save one root- and owner-bound restore job record."""
    root = root.resolve()
    job_id = job.get("restore_job_id") if isinstance(job, dict) else None
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid restore job")
    if job.get("_root") != str(root):
        raise ValueError("Restore job belongs to another workspace")
    if not isinstance(job.get("_wallet"), str) or job.get("_session_kind") not in {"local", "wallet"}:
        raise ValueError("Restore job owner is invalid")
    record = dict(job)
    record["record_schema_version"] = 1
    record["staged_dir"] = str(root / ".restore-staging" / job_id)
    path = _safe(root, _transaction_dir(root, job_id, create=True) / _JOB_FILE)
    _write(path, record)


def load_job(root, job_id):
    """Load a durable job, returning None when this root has no such record."""
    root = root.resolve()
    transaction = _transaction_dir(root, job_id)
    path = _safe(root, transaction / _JOB_FILE)
    if not transaction.exists() or not path.exists():
        return None
    if transaction.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("Restore job record is unsafe")
    record = json.loads(backup._read_snapshot_file(path, max_bytes=4 * 1024 * 1024))
    if (not isinstance(record, dict) or record.get("record_schema_version") != 1
            or record.get("restore_job_id") != job_id
            or record.get("_root") != str(root)
            or not isinstance(record.get("_wallet"), str)
            or not isinstance(record.get("created_at", ""), str)
            or record.get("_session_kind") not in {"local", "wallet"}
            or record.get("staged_dir") != str(root / ".restore-staging" / job_id)):
        # A copied record is not evidence that the new data root owns the job.
        if isinstance(record, dict) and record.get("_root") != str(root):
            return None
        raise ValueError("Restore job record is invalid")
    return record


def load_jobs(root, *, skipped=None):
    """Enumerate durable jobs belonging to this exact data root."""
    root = root.resolve()
    transactions = _safe(root, root / ".restore-transactions")
    if not transactions.exists():
        return []
    if transactions.is_symlink() or not transactions.is_dir():
        raise ValueError("Restore transaction directory is unsafe")
    jobs = []
    for transaction in transactions.iterdir():
        if not _JOB_ID.fullmatch(transaction.name) or transaction.is_symlink():
            continue
        try:
            job = load_job(root, transaction.name)
        except (OSError, ValueError):
            if skipped is None:
                raise
            skipped.append(transaction.name)
            continue
        if job is not None:
            jobs.append(job)
    return sorted(jobs, key=lambda item: item.get("created_at", ""), reverse=True)


def load_history(root, job_id):
    """Return clearly labeled activation/rollback records, never host proof."""
    root = root.resolve()
    transaction = _transaction_dir(root, job_id)
    history = {"activation_receipt": None, "rollback_receipt": None}
    activation = _safe(root, transaction / "activation.json")
    if activation.is_file() and not activation.is_symlink():
        receipt = json.loads(activation.read_text(encoding="utf-8"))
        if (isinstance(receipt, dict) and receipt.get("restore_job_id") == job_id
                and receipt.get("data_root") == str(root)):
            manifest = receipt.get("manifest")
            history["activation_receipt"] = {
                "type": "historical_activation_receipt",
                "restore_job_id": job_id,
                "status": receipt.get("status"),
                "approved": receipt.get("approved") is True,
                "data_root": str(root),
                "backup_id": receipt.get("backup_id"),
                "activated_at": receipt.get("activated_at"),
                "files_restored": receipt.get("files_restored"),
                "quarantined_derived_views": receipt.get("quarantined_derived_views", []),
                "rebuilt_release_id": receipt.get("rebuilt_release_id"),
                "derived_views_rebuilt": receipt.get("derived_views_rebuilt", False),
                "bundle_sha256": manifest.get("bundle_sha256") if isinstance(manifest, dict) else None,
            }
    rollback = _safe(root, transaction / "rollback.json")
    if rollback.is_file() and not rollback.is_symlink():
        receipt = json.loads(rollback.read_text(encoding="utf-8"))
        if isinstance(receipt, dict) and receipt.get("restore_job_id") == job_id:
            history["rollback_receipt"] = {
                "type": "historical_rollback_receipt",
                "restore_job_id": job_id,
                "status": receipt.get("status"),
            }
    return history


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _rollback_pending(root, root_fd, job_id, original):
    """Restore fixed top-level names without traversing partial activation trees."""
    from flowmory import publication

    relative = Path('.restore-transactions') / job_id
    receipt = {"restore_job_id": job_id, "status": "rolled_back"}
    with ExitStack() as stack:
        def directory(path):
            fd = publication._directory(root, path)
            stack.callback(os.close, fd)
            return fd

        transactions_fd = directory(Path('.restore-transactions'))
        job_fd = directory(relative)
        previous_fd = directory(relative / 'previous')
        try:
            discarded_fd = directory(relative / 'rollback-discarded')
        except FileNotFoundError:
            discarded_fd = None

        def entry(fd, name):
            if fd is None:
                return None
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError('Restore rollback entry is unsafe')
            return info

        def private(info):
            if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                raise ValueError('Restore rollback entry has an external hardlink')

        # Check every fixed slot before creating a directory or moving any data.
        plans = []
        for name in _ITEMS:
            old, active, saved = entry(previous_fd, name), entry(root_fd, name), entry(discarded_fd, name)
            if old is not None and not original[name]:
                raise ValueError('Restore rollback contradicts the original-file record')
            isolate = old is not None or not original[name]
            if isolate and active is not None and saved is not None:
                raise ValueError('Restore rollback discard slot already exists')
            if isolate:
                private(old)
                private(active)
            plans.append((name, old, active, isolate))
        activation = entry(job_fd, 'activation.json')
        if activation is not None and entry(discarded_fd, 'activation.json') is not None:
            raise ValueError('Restore rollback receipt discard slot already exists')
        private(activation)
        rollback = entry(job_fd, 'rollback.json')
        if rollback is not None:
            private(rollback)
            existing = json.loads(backup._read_snapshot_file(
                root / relative / 'rollback.json', max_bytes=16 * 1024))
            if not isinstance(existing, dict) or any(existing.get(key) != value for key, value in receipt.items()):
                raise ValueError('Restore rollback receipt conflicts with the pending job')

        def check_directories():
            if publication._directory_identity(root, Path()) != (
                    os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino):
                raise ValueError('Restore root changed during rollback')
            pairs = [(root_fd, '.restore-transactions', transactions_fd),
                     (transactions_fd, job_id, job_fd), (job_fd, 'previous', previous_fd)]
            if discarded_fd is not None:
                pairs.append((job_fd, 'rollback-discarded', discarded_fd))
            for parent, name, fd in pairs:
                current, opened = os.stat(name, dir_fd=parent, follow_symlinks=False), os.fstat(fd)
                if (current.st_dev, current.st_ino, current.st_mode) != (
                        opened.st_dev, opened.st_ino, opened.st_mode):
                    raise ValueError('Restore directory changed during rollback')

        check_directories()
        if discarded_fd is None:
            os.mkdir('rollback-discarded', mode=0o700, dir_fd=job_fd)
            os.fsync(job_fd)
            discarded_fd = directory(relative / 'rollback-discarded')

        def move(source, destination, name, expected):
            check_directories()
            current = entry(source, name)
            fields = ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_nlink')
            if current is None or any(getattr(current, key) != getattr(expected, key) for key in fields):
                raise ValueError('Restore rollback source changed')
            private(current)
            if entry(destination, name) is not None:
                raise ValueError('Restore rollback target already exists')
            os.rename(name, name, src_dir_fd=source, dst_dir_fd=destination)
            # Persist the preserved destination before retiring its former name.
            os.fsync(destination)
            os.fsync(source)

        for name, old, active, isolate in plans:
            if isolate and active is not None:
                move(root_fd, discarded_fd, name, active)
            if old is not None:
                move(previous_fd, root_fd, name, old)
        if activation is not None:
            move(job_fd, discarded_fd, 'activation.json', activation)
        check_directories()
        # A prior attempt may have stopped after rename but before either
        # parent fsync. Repeat these fixed durability steps even when all names
        # already show the restored layout and no rename is needed this time.
        os.fsync(discarded_fd)
        os.fsync(root_fd)
        os.fsync(previous_fd)
        os.fsync(job_fd)
        # A retry may have already written this fixed receipt. Do not overwrite
        # existing evidence or follow a swapped transaction path to publish it.
        if rollback is None:
            if entry(job_fd, 'rollback.json') is not None:
                raise ValueError('Restore rollback receipt appeared during recovery')
            # Same-writer, private-directory replacement keeps a single inode
            # name even if the process exits before temporary-file cleanup.
            publication._write_bytes(root, relative / 'rollback.json',
                                     json.dumps(receipt).encode('utf-8'))
        check_directories()


def recover(root):
    """Idempotently roll back an uncommitted activation; never erase originals."""
    journal = _safe(root, root / _JOURNAL)
    try:
        # The fixed recovery record is under 200 bytes. Reuse the existing
        # nonblocking, inode-checked reader; require a private regular inode
        # before a later unlink can change another file's link metadata.
        limit = 16 * 1024
        with backup._snapshot_stream(journal) as (stream, initial):
            if initial.st_nlink != 1 or initial.st_size > limit:
                raise ValueError("Restore journal is linked or exceeds its size limit")
            content = stream.read(limit + 1)
            if len(content) > limit:
                raise ValueError("Restore journal exceeds its size limit")
        data = json.loads(content.decode("utf-8"))
    except FileNotFoundError:
        return
    if (not isinstance(data, dict)
            or not isinstance(data.get("restore_job_id"), str)
            or not _JOB_ID.fullmatch(data["restore_job_id"])
            or type(data.get("committed")) is not bool
            or not isinstance(data.get("original"), dict)
            or set(data["original"]) != set(_ITEMS)
            or any(type(value) is not bool for value in data["original"].values())):
        raise ValueError("Restore journal is invalid; original data has been preserved")
    job_id = data["restore_job_id"]
    from flowmory import publication
    root_fd = publication._directory(root, Path())
    try:
        def check_journal():
            observed = os.stat(_JOURNAL, dir_fd=root_fd, follow_symlinks=False)
            fields = ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_nlink')
            if any(getattr(observed, key) != getattr(initial, key) for key in fields):
                raise ValueError('Restore journal changed during rollback')
            if publication._directory_identity(root, Path()) != (
                    os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino):
                raise ValueError('Restore root changed during rollback')
        check_journal()
        if not data.get("committed"):
            _rollback_pending(root, root_fd, job_id, data['original'])
        check_journal()
        os.unlink(_JOURNAL, dir_fd=root_fd)
        os.fsync(root_fd)
    finally:
        os.close(root_fd)


@contextmanager
def guard(root):
    """Serialize gateway reads/writes and recover before identity/auth is read."""
    from flowmory.runtime_lock import guard as runtime_guard

    with runtime_guard(root):
        yield


def activate(root, staged, *, job_id, backup_id, manifest):
    """Call under guard after hash checks and explicit activation approval."""
    root = root.resolve()
    if not re.fullmatch(r"rst_[0-9a-f]{16}", job_id):
        raise ValueError("Invalid restore job")
    quarantined_derived = check_withdrawn_evidence(root, manifest, staged=staged)
    transaction = _safe(root, root / ".restore-transactions" / job_id)
    transaction.mkdir(parents=True, exist_ok=True, mode=0o700)
    transaction.parent.chmod(0o700)
    previous, incoming = transaction / "previous", transaction / "incoming"
    # Preparation has not modified active data; failed copies can be retried.
    _remove(incoming)
    incoming.mkdir(mode=0o700)
    previous.mkdir(exist_ok=True, mode=0o700)
    for name in _ITEMS:
        _safe(root, root / name)
        src = staged / name
        if src.is_dir():
            shutil.copytree(src, incoming / name)
        elif src.is_file():
            shutil.copy2(src, incoming / name)
    ensure_user_scope(root, create=True)
    from flowmory.project_export import PORTABLE, inspect_backup
    review_path = incoming / PORTABLE
    if review_path.is_file():
        raw = backup._read_snapshot_file(review_path, max_bytes=8 * 1024 * 1024)
        if hashlib.sha256(raw).hexdigest() != manifest["file_hashes"].get(PORTABLE):
            raise ValueError("Decision review bundle mismatch")
        inspect_backup(raw)
        # A recovered document never becomes this machine's ledger.
        review_path.replace(transaction / "decisions-review.json")
    target_config = None
    for name in _LOCAL_STATE:
        src, dest = _safe(root, root / name), incoming / name
        # Snapshot credentials/identities may never replace this machine's.
        _remove(dest)
        if src.is_dir():
            # Packages and their index stay together on the target machine.
            # Never follow links out of the target's retained vault.
            for path in src.rglob("*"):
                _safe(root, path)
            shutil.copytree(src, dest)
        elif src.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            if name == "state/demo-config.json":
                target_config = json.loads(src.read_text())
    # Approval belongs to this activation, never to an archived machine or prior job.
    approval = incoming / "state/approved-project-map.json"
    _remove(approval)
    approval.parent.mkdir(parents=True, exist_ok=True)
    _write(approval, {})
    from flowmory.decision_store import reconcile_local_state
    reconcile_local_state(root, incoming)

    # Confirmation plans belong to this machine and prior state; invalidate all on activation.
    for plan_dir_rel in ("state/tool-binding-plans", "state/project-sync-plans", "state/restore-relocate-plans"):
        incoming_plans = incoming / plan_dir_rel
        _remove(incoming_plans)
        incoming_plans.mkdir(parents=True, exist_ok=True, mode=0o700)

    # Keep one authenticated historical publication outside the live collector.
    restored_release_path = None
    pointer_path = incoming / "state/federation/release.json"
    if pointer_path.is_file():
        pointer = json.loads(backup._read_snapshot_file(pointer_path))
        relative = pointer.get("path") if isinstance(pointer, dict) else None
        if isinstance(relative, str) and re.fullmatch(r"state/federation/releases/release-[A-Za-z0-9T-]+\.json", relative):
            source = incoming / relative
            if (source.is_file() and hashlib.sha256(backup._read_snapshot_file(source)).hexdigest()
                    == manifest["file_hashes"].get(relative)):
                shutil.copy2(source, transaction / "restored-release.json")
                with (transaction / "restored-release.json").open('rb') as handle:
                    os.fsync(handle.fileno())
                restored_release_path = relative
    portable_path = incoming / "state/collection-portable.json"
    if portable_path.is_file():
        if hashlib.sha256(backup._read_snapshot_file(portable_path)).hexdigest() != manifest["file_hashes"].get("state/collection-portable.json"):
            raise ValueError("Portable collection hash mismatch")
        shutil.copy2(portable_path, transaction / "restored-collection.json")
        with (transaction / "restored-collection.json").open('rb') as handle:
            os.fsync(handle.fileno())

    # Monotonically preserve local withdrawn/forgotten tombstones in _LOCAL_STATE
    # without mutating any portable snapshot file tracked in manifest["file_hashes"],
    # and never overwrite an existing unreadable/corrupt local withdrawal ledger.
    from flowmory.memory_federation import _load_withdrawn_state
    try:
        local_excl, local_forg, local_paused, _ = _load_withdrawn_state(root)
        incoming_excl, _, _, _ = _load_withdrawn_state(incoming)
    except (OSError, ValueError) as exc:
        raise RestoreWithdrawalConflict(
            "Withdrawal state cannot be verified; activation paused"
        ) from exc

    manifest_hashes = manifest.get("file_hashes") if isinstance(manifest, dict) else {}
    if not isinstance(manifest_hashes, dict):
        manifest_hashes = {}

    ledger_rel = "state/local-withdrawn-ledger.json"
    local_ledger_path = root / ledger_rel
    incoming_ledger_path = incoming / ledger_rel
    merged_excluded: dict[str, str] = dict(local_excl)
    merged_forgotten: set[str] = set(local_forg)
    merged_paused_projects: set[str] = set(local_paused)
    merged_excluded.update(incoming_excl)
    if merged_excluded or merged_forgotten or merged_paused_projects or local_ledger_path.is_file():
        incoming_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        _write(incoming_ledger_path, {
            "schema_version": 1,
            "excluded_paths": merged_excluded,
            "forgotten_event_ids": sorted(merged_forgotten),
            "paused_projects": sorted(merged_paused_projects),
        })

    # If state/native-capture.json or published-view-manifest.json is not pinned in
    # manifest["file_hashes"], also union local tombstones into incoming directly.
    local_capture_path = root / "state/native-capture.json"
    incoming_capture_path = incoming / "state/native-capture.json"
    if "state/native-capture.json" not in manifest_hashes and local_capture_path.is_file():
        try:
            local_cap = json.loads(local_capture_path.read_text(encoding="utf-8"))
            if isinstance(local_cap, dict) and local_cap.get("excluded_paths"):
                inc_cap = {}
                if incoming_capture_path.is_file():
                    try:
                        inc_cap = json.loads(incoming_capture_path.read_text(encoding="utf-8"))
                    except Exception:
                        inc_cap = {}
                union_excl = dict(inc_cap.get("excluded_paths") or {})
                union_excl.update(local_cap.get("excluded_paths") or {})
                merged_cap = {**inc_cap, **local_cap, "excluded_paths": union_excl}
                incoming_capture_path.parent.mkdir(parents=True, exist_ok=True)
                _write(incoming_capture_path, merged_cap)
        except Exception:
            pass

    local_manifest_path = root / "state/federation/published-view-manifest.json"
    incoming_manifest_path = incoming / "state/federation/published-view-manifest.json"
    if "state/federation/published-view-manifest.json" not in manifest_hashes and local_manifest_path.is_file():
        try:
            local_m = json.loads(local_manifest_path.read_text(encoding="utf-8"))
            if isinstance(local_m, dict):
                inc_m = {}
                if incoming_manifest_path.is_file():
                    try:
                        inc_m = json.loads(incoming_manifest_path.read_text(encoding="utf-8"))
                    except Exception:
                        inc_m = {}
                merged_global = sorted(set(inc_m.get("global_paths") or []) | set(local_m.get("global_paths") or []))
                merged_projects = dict(inc_m.get("projects") or {})
                for pid, pdata in (local_m.get("projects") or {}).items():
                    if pid not in merged_projects:
                        merged_projects[pid] = pdata
                    elif isinstance(pdata, dict) and isinstance(merged_projects[pid], dict):
                        rel_paths = dict(merged_projects[pid].get("release_paths") or {})
                        for rel_id, paths in (pdata.get("release_paths") or {}).items():
                            rel_paths[rel_id] = sorted(set(rel_paths.get(rel_id) or []) | set(paths or []))
                        merged_projects[pid]["release_paths"] = rel_paths
                merged_manifest = {**inc_m, **local_m, "global_paths": merged_global, "projects": merged_projects}
                incoming_manifest_path.parent.mkdir(parents=True, exist_ok=True)
                _write(incoming_manifest_path, merged_manifest)
        except Exception:
            pass

    quarantined_list: list[str] = []
    rebuilt_release_id: str | None = None
    rebuilt_release_sha256: str | None = None
    if quarantined_derived:
        quarantine_dir = transaction / "quarantined"
        _remove(quarantine_dir)
        quarantine_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for rel in quarantined_derived:
            inc_file = incoming / Path(rel)
            if inc_file.is_file() and not inc_file.is_symlink():
                q_dest = quarantine_dir / Path(rel)
                q_dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(inc_file, q_dest)
                quarantined_list.append(rel)
        from flowmory import memory_federation, project_memory
        owner_id = ensure_user_scope(incoming, create=True)
        project_memory.rebuild_project_pages(incoming)
        # The unpublished incoming runtime is prepared while the live restore
        # lock is held. Use the compiler's guarded path on that private tree.
        with guard(incoming):
            rebuilt = memory_federation.compile_federated_memory(incoming, owner_id=owner_id)
        rebuilt_release_id = rebuilt.get("release_id")
        if isinstance(rebuilt_release_id, str) and rebuilt_release_id:
            rebuilt_rel_file = incoming / memory_federation.RELEASES_DIR / f"{rebuilt_release_id}.json"
            if rebuilt_rel_file.is_file():
                rebuilt_release_sha256 = hashlib.sha256(rebuilt_rel_file.read_bytes()).hexdigest()

    files_restored = 0
    retained = (
        *_LOCAL_STATE,
        "state/approved-project-map.json",
        "state/tool-binding-plans",
        "state/project-sync-plans",
        "state/restore-relocate-plans",
    )
    for relative, digest in manifest["file_hashes"].items():
        if relative in quarantined_list or any(
            relative == local or relative.startswith(local + "/") for local in retained
        ):
            continue
        path = incoming / relative
        if path.is_file() and hashlib.sha256(backup._read_snapshot_file(path)).hexdigest() == digest:
            files_restored += 1

    # Freeze complete new trees on disk before the durable journal enables swaps.
    for path in incoming.rglob("*"):
        if path.is_file():
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
    for path in sorted((p for p in incoming.rglob("*") if p.is_dir()), reverse=True):
        _sync_directory(path)
    _sync_directory(incoming)
    _sync_directory(transaction)
    _sync_directory(transaction.parent)
    journal = {"restore_job_id": job_id, "committed": False,
               "original": {name: (root / name).exists() for name in _ITEMS}}
    _write(root / _JOURNAL, journal)
    try:
        for name in _ITEMS:
            active, old, new = root / name, previous / name, incoming / name
            if active.exists():
                os.replace(active, old)
                _sync_directory(root)
                _sync_directory(previous)
            if new.exists():
                os.replace(new, active)
                _sync_directory(incoming)
                _sync_directory(root)
        receipt = {"schema_version": 1, "restore_job_id": job_id,
                   "status": "awaiting_host_readback", "approved": True,
                   "data_root": str(root), "backup_id": backup_id, "manifest": manifest,
                   "activated_at": datetime.now(UTC).isoformat(),
                   "target_demo_config": target_config,
                   "restored_release_path": restored_release_path,
                   "quarantined_derived_views": quarantined_list,
                   "rebuilt_release_id": rebuilt_release_id,
                   "rebuilt_release_sha256": rebuilt_release_sha256,
                   "derived_views_rebuilt": bool(quarantined_list),
                   "files_restored": files_restored}
        _write(transaction / "activation.json", receipt)
        _write(root / _JOURNAL, {**journal, "committed": True})
    except BaseException as exc:
        # SIGKILL bypasses this handler; the next guard() recovers from the journal.
        pending = root / _JOURNAL
        if pending.exists() and json.loads(pending.read_text()).get("committed"):
            raise RestoreCommitUncertainError(
                "Restore activation needs verification; commit durability was not confirmed. "
                "Original data remains in the transaction's previous directory."
            ) from exc
        try:
            recover(root)
        except Exception as rollback_error:
            raise RestoreActivationError("Restore interrupted; original data retained. Restart to retry rollback.") from rollback_error
        raise RestoreActivationError("Restore failed; original data was restored. Prepare a new restore.") from exc

    # The commit is durable. Cleanup failure leaves a committed journal for the
    # next request; it must never turn a committed restore into a false rollback.
    try:
        (root / _JOURNAL).unlink()
        _sync_directory(root)
    except OSError:
        pass
    return receipt
