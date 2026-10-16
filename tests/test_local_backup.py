"""Wallet-free local sessions exercise the real encrypted HTTP recovery flow."""
import base64
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading

import pytest

from flowmory import gateway, key_store, webauth
from tests.test_snapshot_download import login


@pytest.fixture(autouse=True)
def isolated_secrets(monkeypatch):
    # Only replace OS storage; encryption, manifests and HTTP remain real.
    keys = {}
    monkeypatch.setattr(key_store, "_save_key_to_storage", lambda root, vid, key: keys.update({(root, vid): key}))
    monkeypatch.setattr(key_store, "_load_key_from_storage", lambda root, vid: keys.get((root, vid)))
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setattr(webauth, "_LOCAL_SESSIONS", {}, raising=False)
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    monkeypatch.setattr(gateway, "_BACKUP_JOBS", {})


@contextmanager
def http_api(root, remote_peer=False):
    handler = gateway.make_handler(root)
    if remote_peer:
        class RemotePeerHandler(handler):
            def setup(self):
                super().setup()
                self.client_address = ("192.0.2.10", self.client_address[1])
        handler = RemotePeerHandler
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, body=None, token=None, headers=None):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        request_headers = {"Content-Type": "application/json"}
        if token:
            request_headers["Authorization"] = "Bearer " + token
        request_headers.update(headers or {})
        connection.request(method, path, json.dumps(body) if body is not None else None, request_headers)
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data.get("data", data)
    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def call(root, method, path, body=None, token=None, params=None):
    return gateway.handle_api(root, method, path, params, body, "Bearer " + token if token else "")


def local(root):
    return call(root, "POST", "/api/auth/local", {})


def setup_snapshot(root):
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "sample.md").write_text("Synthetic portable memory")
    session = local(root)
    vault = call(root, "POST", "/api/vault/setup", {}, session["token"])
    unlocked = call(root, "POST", "/api/vault/unlock", {"vault_id": vault["vault_id"]}, session["token"])
    return session, vault, unlocked


def test_local_http_export_and_fresh_runtime_recovery(tmp_path, monkeypatch):
    source, fresh = tmp_path / "source", tmp_path / "fresh"
    source.mkdir()
    fresh.mkdir()
    (source / "wiki").mkdir()
    (source / "wiki" / "sample.md").write_text("Synthetic portable memory")
    with http_api(source) as request:
        status, session = request("POST", "/api/auth/local", {})
        assert status == 200, session
        assert session["kind"] == "local"
        assert session["wallet"].startswith("local:")
        token = session["token"]
        status, vault = request("POST", "/api/vault/setup", {}, token)
        assert status == 200, vault
        status, verified = request("POST", "/api/vault/verify-recovery", vault, token)
        assert status == 200 and verified["recovery_verified"]
        status, unlocked = request("POST", "/api/vault/unlock", {"vault_id": vault["vault_id"]}, token)
        assert status == 200, unlocked
        status, record = request("POST", "/api/backup/create", {**unlocked, "mode": "local"}, token)
        assert status == 200, record
        status, envelope = request("GET", "/api/backup/download?backup_id=" + record["backup_id"], token=token)
        assert status == 200 and base64.b64decode(envelope["encrypted_payload_b64"]).startswith(b"LWM3")
    # Drop all handles and sessions as a process restart does; source keys cannot help recovery.
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setattr(webauth, "_LOCAL_SESSIONS", {})
    monkeypatch.setattr(key_store, "_load_key_from_storage", lambda *_: None)
    with http_api(fresh) as request:
        status, session = request("POST", "/api/auth/local", {})
        assert status == 200
        token = session["token"]
        status, prepared = request("POST", "/api/restore/prepare", {**envelope, "recovery_code": vault["recovery_code"]}, token)
        assert status == 200 and prepared["status"] == "staged", prepared
        assert not (fresh / "wiki" / "sample.md").exists()
        status, _ = request("POST", "/api/restore/activate", {"restore_job_id": prepared["restore_job_id"]}, token)
        assert status == 400
        status, activated = request("POST", "/api/restore/activate", {"restore_job_id": prepared["restore_job_id"], "approved": True}, token)
        assert status == 200 and activated["status"] == "awaiting_host_readback", activated
        assert (fresh / "wiki" / "sample.md").read_text() == "Synthetic portable memory"
        assert request("GET", "/api/auth/me", token=token)[0] == 200
    assert not (source / webauth.AUTH_FILE).exists()
    assert not (fresh / webauth.AUTH_FILE).exists()


def test_legacy_wallet_backup_requires_staged_explicit_activation(tmp_path, monkeypatch):
    from flowmory import backup, local_tools
    from tests.test_two_entry_gateway import wallet_identity

    source, root, external_target = (tmp_path / name for name in ("source", "workspace", "external-target"))
    for directory in (source / "wiki", root / "wiki", external_target / "wiki"):
        directory.mkdir(parents=True)
    (source / "wiki" / "portable.md").write_text("Synthetic legacy recovery")
    (root / "wiki" / "current.md").write_text("Current workspace data")
    (external_target / "wiki" / "existing.md").write_text("External target data")

    key, address = wallet_identity()
    nonce = webauth.handle_wallet_nonce(root, {"address": address})["nonce"]
    session = webauth.handle_wallet_verify(root, {
        "address": address, "nonce": nonce, "signature": key.sign(nonce.encode()).hex(),
    })
    signature = key.sign(backup.get_derivation_message(address).encode()).hex()
    bundle = backup.create_backup_bundle(source)
    record = backup.save_encrypted_backup(
        root,
        wallet=address,
        tar_bytes=bundle["tar_bytes"],
        key=backup.derive_key_from_signature(bytes.fromhex(signature)),
        manifest=bundle["manifest"],
    )
    legacy_id = record["backup_id"]
    rebind_calls = []
    monkeypatch.setattr(local_tools, "rebind_all", lambda *args, **kwargs: rebind_calls.append(args))
    token = session["token"]

    with pytest.raises(gateway.ApiError) as denied:
        call(root, "POST", "/api/backup/restore", {
            "backup_id": legacy_id, "signature": signature, "target_dir": str(external_target),
        }, token)
    assert denied.value.code == "E_STAGED_RESTORE_REQUIRED"
    assert (external_target / "wiki" / "existing.md").read_text() == "External target data"
    assert not (external_target / "wiki" / "portable.md").exists()
    assert rebind_calls == []

    prepared = call(root, "POST", "/api/restore/prepare", {
        "backup_id": legacy_id, "signature": signature,
    }, token)
    assert prepared["status"] == "staged", prepared
    assert (root / "wiki" / "current.md").read_text() == "Current workspace data"

    with pytest.raises(ValueError, match="Explicit activation approval is required"):
        call(root, "POST", "/api/restore/activate", {
            "restore_job_id": prepared["restore_job_id"],
        }, token)
    assert (root / "wiki" / "current.md").read_text() == "Current workspace data"

    activated = call(root, "POST", "/api/restore/activate", {
        "restore_job_id": prepared["restore_job_id"], "approved": True,
    }, token)
    assert activated["status"] == "awaiting_host_readback", activated
    assert (root / "wiki" / "portable.md").read_text() == "Synthetic legacy recovery"
    assert not (root / "wiki" / "current.md").exists()
    assert rebind_calls == []


@pytest.mark.parametrize("count,accepted", [(19_999, True), (20_000, False)])
def test_restore_prepare_obeys_20000_archive_entry_limit(tmp_path, count, accepted):
    import hashlib
    import io
    import tarfile

    from flowmory import backup

    backup_id = "bk_0123456789abcdef"
    root_key = b"r" * 32
    files = {f"wiki/item-{index:05}.txt": b"" for index in range(count)}
    manifest = {
        "manifest_version": 2,
        "product": backup.PRODUCT,
        "created_at": "2026-10-16T00:00:00+00:00",
        "total_files": count,
        "total_bytes": 0,
        "file_hashes": {name: hashlib.sha256(content).hexdigest() for name, content in files.items()},
        "project_ids": [],
        "safe_dirs": list(backup.SAFE_DIRS),
    }
    tar_bytes = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w:gz", format=tarfile.USTAR_FORMAT) as archive:
        for name in files:
            member = tarfile.TarInfo(name)
            member.size = 0
            archive.addfile(member, io.BytesIO())
        manifest_bytes = json.dumps(manifest).encode("utf-8")
        member = tarfile.TarInfo(backup.MANIFEST_FILENAME)
        member.size = len(manifest_bytes)
        archive.addfile(member, io.BytesIO(manifest_bytes))
    package, _ = backup.encrypt_format3(
        tar_bytes.getvalue(), root_key, vault_id="synthetic-vault", snapshot_id=backup_id,
    )
    session = local(tmp_path)

    body = {
        "backup_id": backup_id,
        "encrypted_payload_b64": base64.b64encode(package).decode("ascii"),
        "recovery_code": key_store.encode_recovery_code(root_key),
    }
    if accepted:
        prepared = call(tmp_path, "POST", "/api/restore/prepare", body, session["token"])
        assert prepared["status"] == "staged" and prepared["files_count"] == count
        assert not (tmp_path / "wiki" / "item-00000.txt").exists()
    else:
        with pytest.raises(ValueError, match="20,000 archive entry limit"):
            call(tmp_path, "POST", "/api/restore/prepare", body, session["token"])


@pytest.mark.parametrize("headers,status", [
    ({"Origin": "https://example.com"}, 403),
    ({"Origin": "http://localhost:9999"}, 403),
    ({"Sec-Fetch-Site": "cross-site"}, 403),
    ({"Host": "example.com"}, 403),
    ({"Content-Type": "text/plain"}, 415),
])
def test_local_issuance_preserves_http_guards(tmp_path, headers, status):
    with http_api(tmp_path) as request:
        assert request("POST", "/api/auth/local", {}, headers=headers)[0] == status


def test_local_issuance_rejects_non_loopback_peer(tmp_path):
    with http_api(tmp_path, remote_peer=True) as request:
        assert request("POST", "/api/auth/local", {})[0] == 403


def test_session_is_root_bound_memory_only_expiring_and_revocable(tmp_path, monkeypatch):
    source, other = tmp_path / "source", tmp_path / "other"
    source.mkdir()
    other.mkdir()
    session = local(source)
    token = session["token"]
    assert call(source, "GET", "/api/auth/me", token=token) == {"wallet": session["wallet"], "principal": session["wallet"], "kind": "local"}
    assert list(source.rglob("*")) == []
    with pytest.raises(gateway.ApiError) as error:
        call(other, "GET", "/api/auth/me", token=token)
    assert error.value.status == 401
    call(source, "POST", "/api/auth/logout", {}, token)
    with pytest.raises(gateway.ApiError):
        call(source, "GET", "/api/auth/me", token=token)
    assert list(source.rglob("*")) == []
    token = local(source)["token"]
    now = webauth.time.time()
    monkeypatch.setattr(webauth.time, "time", lambda: now + webauth.SESSION_TTL + 1)
    with pytest.raises(gateway.ApiError):
        call(source, "GET", "/api/auth/me", token=token)


@pytest.mark.parametrize("method,path", [("POST", "/api/vault/setup"), ("GET", "/api/backup/list"), ("GET", "/api/backup/download"), ("GET", "/api/backup/jobs/job_fake"), ("POST", "/api/restore/prepare"), ("POST", "/api/restore/activate")])
def test_protected_routes_require_session(tmp_path, method, path):
    with http_api(tmp_path) as request:
        assert request(method, path, {} if method == "POST" else None)[0] == 401


def test_local_listing_recovers_old_wallet_backups_but_wallet_is_still_filtered(tmp_path):
    session, vault, unlocked = setup_snapshot(tmp_path)
    owner, owner_auth = login(tmp_path)
    wallet_key = key_store.unlock_vault(tmp_path, vault["vault_id"], session_wallet=owner)
    record = gateway.handle_api(tmp_path, "POST", "/api/backup/create", body=wallet_key, auth_header=owner_auth)
    records = call(tmp_path, "GET", "/api/backup/list", token=session["token"])
    assert record["backup_id"] in [row["backup_id"] for row in records]
    envelope = call(tmp_path, "GET", "/api/backup/download", token=session["token"], params={"backup_id": [record["backup_id"]]})
    assert envelope["backup_id"] == record["backup_id"]
    _, other_auth = login(tmp_path)
    assert gateway.handle_api(tmp_path, "GET", "/api/backup/list", auth_header=other_auth) == []
    with pytest.raises(gateway.ApiError):
        gateway.handle_api(tmp_path, "GET", "/api/backup/download", {"backup_id": [record["backup_id"]]}, auth_header=other_auth)
    assert call(tmp_path, "POST", "/api/restore/prepare", {"backup_id": record["backup_id"], "recovery_code": vault["recovery_code"]}, session["token"])["status"] == "staged"


def test_local_sessions_cannot_use_remote_or_legacy_backup_paths(tmp_path):
    token = local(tmp_path)["token"]
    with pytest.raises(gateway.ApiError) as error:
        call(tmp_path, "POST", "/api/backup/create", {"mode": "remote"}, token)
    assert error.value.status == 403
    with pytest.raises(gateway.ApiError) as error:
        call(tmp_path, "POST", "/api/backup/restore", {}, token)
    assert error.value.status == 403
    assert not (tmp_path / "state" / "vault" / "backups").exists()


def test_wrong_recovery_code_and_tampered_package_never_activate(tmp_path):
    session, vault, unlocked = setup_snapshot(tmp_path)
    token = session["token"]
    record = call(tmp_path, "POST", "/api/backup/create", unlocked, token)
    envelope = call(tmp_path, "GET", "/api/backup/download", token=token, params={"backup_id": [record["backup_id"]]})
    bad_code = key_store.encode_recovery_code(b"x" * 32)
    with pytest.raises(ValueError):
        call(tmp_path, "POST", "/api/restore/prepare", {**envelope, "recovery_code": bad_code}, token)
    data = bytearray(base64.b64decode(envelope["encrypted_payload_b64"]))
    data[-1] ^= 1
    with pytest.raises(ValueError):
        call(tmp_path, "POST", "/api/restore/prepare", {**envelope, "encrypted_payload_b64": base64.b64encode(data).decode(), "recovery_code": vault["recovery_code"]}, token)
    assert not gateway._RESTORE_JOBS
    assert (tmp_path / "wiki" / "sample.md").read_text() == "Synthetic portable memory"


def test_key_handles_and_jobs_cannot_cross_local_sessions(tmp_path):
    session, vault, unlocked = setup_snapshot(tmp_path)
    other = local(tmp_path)
    with pytest.raises(PermissionError, match="session"):
        call(tmp_path, "POST", "/api/backup/create", unlocked, other["token"])
    record = call(tmp_path, "POST", "/api/backup/create", unlocked, session["token"])
    with pytest.raises(gateway.ApiError) as error:
        call(tmp_path, "GET", "/api/backup/jobs/" + record["job_id"], token=other["token"])
    assert error.value.status == 403
    job = call(tmp_path, "GET", "/api/backup/jobs/" + record["job_id"], token=session["token"])
    assert job["status"] == "succeeded" and not any(key.startswith("_") for key in job)


def test_backup_cannot_succeed_if_output_exceeds_restore_limit(tmp_path, monkeypatch):
    session, vault, unlocked = setup_snapshot(tmp_path)
    monkeypatch.setattr(gateway, "MAX_BACKUP_BYTES", 128)
    with pytest.raises(ValueError, match="encrypted package limit"):
        call(tmp_path, "POST", "/api/backup/create", unlocked, session["token"])
    assert call(tmp_path, "GET", "/api/backup/list", token=session["token"]) == []
    assert not list((tmp_path / "state" / "vault" / "backups").glob("*.flowmory3"))
    assert not any(job.get("status") == "succeeded" for job in gateway._BACKUP_JOBS.values())


def test_vault_lock_cannot_revoke_another_local_sessions_key(tmp_path):
    session, vault, unlocked = setup_snapshot(tmp_path)
    other = local(tmp_path)
    with pytest.raises(PermissionError, match="session"):
        call(tmp_path, "POST", "/api/vault/lock", unlocked, other["token"])
    assert key_store.get_root_key(unlocked["key_handle"], session_wallet=session["wallet"])
    call(tmp_path, "POST", "/api/vault/lock", unlocked, session["token"])
    with pytest.raises(ValueError, match="expired key handle"):
        key_store.get_root_key(unlocked["key_handle"], session_wallet=session["wallet"])


def test_create_and_restore_enforce_expanded_tar_limit_before_writing(tmp_path, monkeypatch):
    session, vault, unlocked = setup_snapshot(tmp_path)
    token = session["token"]
    record = call(tmp_path, "POST", "/api/backup/create", unlocked, token)
    envelope = call(tmp_path, "GET", "/api/backup/download", token=token, params={"backup_id": [record["backup_id"]]})
    previous = list((tmp_path / "state" / "vault" / "backups").glob("*"))
    monkeypatch.setattr(gateway, "MAX_EXPANDED_BACKUP_BYTES", 128, raising=False)
    with pytest.raises(ValueError, match="expanded snapshot limit"):
        call(tmp_path, "POST", "/api/backup/create", unlocked, token)
    assert list((tmp_path / "state" / "vault" / "backups").glob("*")) == previous
    with pytest.raises(ValueError, match="expanded snapshot limit"):
        call(tmp_path, "POST", "/api/restore/prepare", {**envelope, "recovery_code": vault["recovery_code"]}, token)
    assert not (tmp_path / ".restore-staging").exists()


@pytest.mark.parametrize("legacy", [{"signature": "ab" * 64}, {"packed_ciphertext_base64": "eA=="}])
def test_local_creation_requires_random_vault_key_handle(tmp_path, legacy):
    session = local(tmp_path)
    with pytest.raises(ValueError, match="key_handle"):
        call(tmp_path, "POST", "/api/backup/create", legacy, session["token"])
    assert not (tmp_path / "state" / "vault" / "backups").exists()


def test_backup_rejects_file_count_above_offline_limit_before_saving(tmp_path, monkeypatch):
    session, vault, unlocked = setup_snapshot(tmp_path)
    (tmp_path / "wiki" / "second.md").write_text("A second synthetic memory")
    monkeypatch.setattr(gateway, "MAX_BACKUP_FILES", 1, raising=False)
    with pytest.raises(ValueError, match="file count limit"):
        call(tmp_path, "POST", "/api/backup/create", unlocked, session["token"])
    assert not (tmp_path / "state" / "vault" / "backups").exists()
    assert not (tmp_path / "state" / "vault" / "backup-index.json").exists()
    assert not gateway._BACKUP_JOBS


def test_new_backup_excludes_machine_owner_marker(tmp_path):
    import io
    import tarfile
    from flowmory import backup, user_scope

    session, vault, unlocked = setup_snapshot(tmp_path)
    user_scope.ensure_user_scope(tmp_path, create=True)
    record = call(tmp_path, "POST", "/api/backup/create", unlocked, session["token"])
    assert "state/user-scope.json" not in record["manifest"]["file_hashes"]
    package = tmp_path / "state" / "vault" / "backups" / (record["backup_id"] + ".flowmory3")
    decrypted, _ = backup.decrypt_format3(package.read_bytes(), key_store.decode_recovery_code(vault["recovery_code"]))
    with tarfile.open(fileobj=io.BytesIO(decrypted), mode="r:gz") as archive:
        assert "state/user-scope.json" not in archive.getnames()
    assert (tmp_path / user_scope.SCOPE_PATH).is_file()


@pytest.mark.parametrize("existing_target_scope", [True, False])
def test_legacy_foreign_owner_snapshot_keeps_target_identity_after_http_activation(tmp_path, monkeypatch, existing_target_scope):
    import hashlib
    import io
    import os
    from pathlib import Path
    import tarfile
    from flowmory import backup, user_scope

    # Construct a genuine old package directly: current exporters must omit this marker.
    foreign_scope = json.dumps({"schema_version": 1, "owner_id": "synthetic-source", "os_uid": -123}).encode()
    files = {"state/user-scope.json": foreign_scope, "wiki/portable.md": b"Synthetic cross-machine memory"}
    manifest = {"manifest_version": 2, "total_files": len(files), "total_bytes": sum(map(len, files.values())),
                "file_hashes": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
    tar_bytes = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w:gz") as archive:
        for name, content in {backup.MANIFEST_FILENAME: json.dumps(manifest).encode(), **files}.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    root_key = b"\x19" * 32
    vault_id = "vlt_" + hashlib.sha256(root_key).hexdigest()[:12]
    package, _ = backup.encrypt_format3(tar_bytes.getvalue(), root_key, vault_id=vault_id, snapshot_id="bk_0123456789abcdef")
    recovery_code = key_store.encode_recovery_code(root_key)
    monkeypatch.setenv("FLOWMORY_USER_ID", "synthetic-target")
    scope_path = tmp_path / user_scope.SCOPE_PATH
    original_scope = None
    if existing_target_scope:
        user_scope.ensure_user_scope(tmp_path, create=True)
        original_scope = scope_path.read_bytes()
    with http_api(tmp_path) as request:
        status, session = request("POST", "/api/auth/local", {})
        assert status == 200, session
        token = session["token"]
        status, prepared = request("POST", "/api/restore/prepare", {
            "backup_id": "bk_0123456789abcdef", "encrypted_payload_b64": base64.b64encode(package).decode(),
            "recovery_code": recovery_code,
        }, token)
        assert status == 200, prepared
        staged_scope = Path(prepared["staged_dir"]) / user_scope.SCOPE_PATH
        assert staged_scope.read_bytes() == foreign_scope
        status, activated = request("POST", "/api/restore/activate", {
            "restore_job_id": prepared["restore_job_id"], "approved": True,
        }, token)
        assert status == 200 and activated["status"] == "awaiting_host_readback", activated
        assert staged_scope.read_bytes() == foreign_scope
        assert user_scope.ensure_user_scope(tmp_path) == "synthetic-target"
        scope = json.loads(scope_path.read_bytes())
        assert scope["os_uid"] == os.getuid()
        if original_scope is not None:
            assert scope_path.read_bytes() == original_scope
        assert request("GET", "/api/runtime/status", token=token)[0] == 200
        status, unlocked = request("POST", "/api/vault/unlock", {"vault_id": vault_id, "recovery_code": recovery_code}, token)
        assert status == 200, unlocked
        status, record = request("POST", "/api/backup/create", unlocked, token)
        assert status == 200 and record["status"] == "complete", record
        assert "state/user-scope.json" not in record["manifest"]["file_hashes"]
        assert (tmp_path / "wiki" / "portable.md").read_bytes() == b"Synthetic cross-machine memory"
