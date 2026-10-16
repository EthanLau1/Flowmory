"""Recovery failures must preserve the target; no native host proof is simulated."""
import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest

from flowmory import backup, gateway, key_store, restore_activation


def prepare(root, source):
    root.mkdir(exist_ok=True)
    from flowmory.user_scope import ensure_user_scope
    ensure_user_scope(root, create=True)
    session = gateway.handle_api(root, "POST", "/api/auth/local", body={})
    key = b"\x17" * 32
    bundle = backup.create_backup_bundle(source)
    package, _ = backup.encrypt_format3(bundle["tar_bytes"], key,
        vault_id="vlt_test", snapshot_id="bk_1234567890abcdef")
    job = gateway.handle_api(root, "POST", "/api/restore/prepare", body={
        "backup_id": "bk_1234567890abcdef",
        "encrypted_payload_b64": base64.b64encode(package).decode(),
        "recovery_code": key_store.encode_recovery_code(key),
    }, auth_header="Bearer " + session["token"])
    return session, job


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
        for name in (*backup.SAFE_DIRS, backup.MANIFEST_FILENAME)
        for p in ([root / name] if (root / name).is_file() else (root / name).rglob("*"))
        if p.is_file()}


def populate(root, text):
    root.mkdir(exist_ok=True)
    for name in backup.SAFE_DIRS:
        (root / name).mkdir(exist_ok=True)
        (root / name / "memory.txt").write_text(text)


def test_failed_activation_preserves_all_target_data(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    populate(source, "restored memory")
    populate(target, "original memory")
    session, job = prepare(target, source)
    before = tree(target)
    original = restore_activation.shutil.copytree

    def disk_failure(src, dst, *args, **kwargs):
        if ".restore-staging" in str(src):
            raise OSError("synthetic disk failure")
        return original(src, dst, *args, **kwargs)

    monkeypatch.setattr(restore_activation.shutil, "copytree", disk_failure)
    with pytest.raises(gateway.ApiError) as caught:
        gateway.handle_api(target, "POST", "/api/restore/activate", body={
            "restore_job_id": job["restore_job_id"], "approved": True,
        }, auth_header="Bearer " + session["token"])
    assert caught.value.code == "E_RESTORE_INTERRUPTED"
    assert tree(target) == before


def test_transaction_temp_link_never_writes_outside_runtime(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    populate(source, "restored memory")
    populate(target, "original memory")
    session, job = prepare(target, source)
    outside = tmp_path / "unrelated.txt"
    outside.write_text("untouched outside the runtime")
    (target / ".restore-transaction.tmp").symlink_to(outside)
    gateway.handle_api(target, "POST", "/api/restore/activate", body={
        "restore_job_id": job["restore_job_id"], "approved": True,
    }, auth_header="Bearer " + session["token"])
    assert outside.read_text() == "untouched outside the runtime"


@pytest.mark.parametrize("directory", ["wiki", "state", "receipt"])
def test_killed_activation_is_rolled_back_before_next_request(tmp_path, directory):
    source, target = tmp_path / "source", tmp_path / "target"
    populate(source, "restored memory")
    populate(target, "original memory")
    # The child prepares and really dies just after replacing one target tree.
    code = '''import json, os, sys
from pathlib import Path
from tests.test_restore_interruption import prepare, tree
from flowmory import gateway
target, source, directory = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
session, job = prepare(target, source)
(target.parent / "before.json").write_text(json.dumps({k:v.hex() for k,v in tree(target).items()}))
replace = os.replace
def crash(src, dst):
    result = replace(src, dst)
    if (Path(dst) == target / directory and ".restore-transactions" in str(src)) or (
            directory == "receipt" and Path(dst).name == "activation.json"):
        os._exit(73)
    return result
os.replace = crash
gateway.handle_api(target, "POST", "/api/restore/activate", body={
    "restore_job_id":job["restore_job_id"], "approved":True}, auth_header="Bearer " + session["token"])
'''
    result = subprocess.run([sys.executable, "-c", code, str(target), str(source), directory],
        check=False, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
    assert result.returncode == 73, result.stdout + result.stderr
    before = {k: bytes.fromhex(v) for k, v in json.loads((tmp_path / "before.json").read_text()).items()}
    gateway.handle_api(target, "POST", "/api/auth/local", body={})
    assert tree(target) == before
    gateway.handle_api(target, "POST", "/api/auth/local", body={})
    assert tree(target) == before


def test_failure_after_swapping_data_really_rolls_back(tmp_path, monkeypatch):
    from flowmory import restore_activation
    source, target = tmp_path / "source", tmp_path / "target"
    populate(source, "restored memory")
    populate(target, "original memory")
    session, job = prepare(target, source)
    before = tree(target)
    replace = restore_activation.os.replace
    failed = False
    def fail_once(src, dst):
        nonlocal failed
        result = replace(src, dst)
        if Path(dst) == target / "state" and not failed:
            failed = True
            raise OSError("synthetic rename completion failure")
        return result
    monkeypatch.setattr(restore_activation.os, "replace", fail_once)
    with pytest.raises(gateway.ApiError, match="original data was restored"):
        gateway.handle_api(target, "POST", "/api/restore/activate", body={
            "restore_job_id": job["restore_job_id"], "approved": True,
        }, auth_header="Bearer " + session["token"])
    assert tree(target) == before


def test_commit_fsync_failure_never_reports_a_false_rollback(tmp_path, monkeypatch):
    from flowmory import restore_activation
    source, target = tmp_path / "source", tmp_path / "target"
    populate(source, "restored memory")
    populate(target, "original memory")
    session, job = prepare(target, source)
    sync = restore_activation._sync_directory
    def fail_after_commit(path):
        journal = target / ".restore-transaction.json"
        if journal.exists() and json.loads(journal.read_text()).get("committed"):
            raise OSError("synthetic commit fsync failure")
        return sync(path)
    monkeypatch.setattr(restore_activation, "_sync_directory", fail_after_commit)
    with pytest.raises(gateway.ApiError) as caught:
        gateway.handle_api(target, "POST", "/api/restore/activate", body={
            "restore_job_id": job["restore_job_id"], "approved": True,
        }, auth_header="Bearer " + session["token"])
    assert caught.value.code == "E_RESTORE_COMMIT_UNCERTAIN"
    assert gateway._RESTORE_JOBS[job["restore_job_id"]]["status"] == "activation_uncertain"
    assert (target / "wiki/memory.txt").read_text() == "restored memory"
    previous = target / ".restore-transactions" / job["restore_job_id"] / "previous"
    assert (previous / "wiki/memory.txt").read_text() == "original memory"
    monkeypatch.setattr(restore_activation, "_sync_directory", sync)
    gateway.handle_api(target, "POST", "/api/auth/local", body={})
    assert (target / "wiki/memory.txt").read_text() == "restored memory"


def test_activation_records_approval_and_preserves_target_identity(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    populate(source, "restored memory")
    populate(target, "original memory")
    config = {"demo": True, "instance_id": "target-instance", "project_path": str(tmp_path / "target-project")}
    (target / "state/demo-config.json").write_text(json.dumps(config))
    (target / "state/vaults").mkdir()
    (target / "state/vaults/target.meta.json").write_text('{"vault_id":"target"}')
    (source / "state/demo-config.json").write_text('{"demo":true,"project_path":"/old/machine/project"}')
    session, job = prepare(target, source)
    scope = (target / "state/user-scope.json").read_bytes()
    result = gateway.handle_api(target, "POST", "/api/restore/activate", body={
        "restore_job_id": job["restore_job_id"], "approved": True,
    }, auth_header="Bearer " + session["token"])
    assert result["tools_rebound"] == []
    assert result["files_restored"] == 4
    assert json.loads((target / "state/demo-config.json").read_text()) == config
    assert (target / "state/user-scope.json").read_bytes() == scope
    assert (target / "state/vaults/target.meta.json").read_text() == '{"vault_id":"target"}'
    receipt = json.loads((target / ".restore-transactions" / job["restore_job_id"] / "activation.json").read_text())
    assert receipt["approved"] is True and receipt["status"] == "awaiting_host_readback"
    assert receipt["data_root"] == str(target.resolve())
    assert receipt["target_demo_config"] == config
    assert receipt["manifest"] == job["manifest"]
    for name in backup.SAFE_DIRS:
        assert (target / name / "memory.txt").read_text() == "restored memory"
