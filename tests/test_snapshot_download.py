"""Real encrypted download/import and two-phase restore protection checks."""
import base64
import hashlib
import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from flowmory import gateway, key_store, webauth


def login(root):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    value, address = int.from_bytes(raw, "big"), ""
    while value:
        value, digit = divmod(value, 58)
        address = webauth._BASE58[digit] + address
    address = "1" * (len(raw) - len(raw.lstrip(b"\0"))) + address
    nonce = webauth.handle_wallet_nonce(root, {"address": address})["nonce"]
    session = webauth.handle_wallet_verify(root, {
        "address": address, "nonce": nonce, "signature": key.sign(nonce.encode()).hex(),
    })
    return address, "Bearer " + session["token"]


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    # Keep every key and session synthetic and isolated from the machine keychain.
    keys = {}
    monkeypatch.setattr(key_store, "_save_key_to_storage", lambda root, vid, key: keys.update({(root, vid): key}))
    monkeypatch.setattr(key_store, "_load_key_from_storage", lambda root, vid: keys.get((root, vid)))
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    root = tmp_path / "workspace"
    root.mkdir()
    wiki = root / "wiki"
    wiki.mkdir()
    (wiki / "sample.md").write_text("Synthetic remembered context")
    address, auth = login(root)
    vault = key_store.create_vault(root)
    unlocked = key_store.unlock_vault(root, vault["vault_id"], session_wallet=address)
    record = gateway.handle_api(root, "POST", "/api/backup/create", body={
        "vault_id": vault["vault_id"], "key_handle": unlocked["key_handle"],
    }, auth_header=auth)
    return root, auth, vault, unlocked, record


def download(snapshot):
    root, auth, _, _, record = snapshot
    return gateway.handle_api(root, "GET", "/api/backup/download", {
        "backup_id": [record["backup_id"]],
    }, auth_header=auth)


def prepare(snapshot, **extra):
    root, auth, _, unlocked, record = snapshot
    return gateway.handle_api(root, "POST", "/api/restore/prepare", body={
        "backup_id": record["backup_id"], "key_handle": unlocked["key_handle"], **extra,
    }, auth_header=auth)


def test_download_envelope_can_be_imported_to_fresh_workspace(snapshot, tmp_path):
    envelope = download(snapshot)
    package = base64.b64decode(envelope["encrypted_payload_b64"], validate=True)
    assert package.startswith(b"LWM3")
    assert envelope["sha256"] == hashlib.sha256(package).hexdigest()
    assert envelope["byte_size"] == len(package)
    assert set(envelope) == {"format", "backup_id", "encrypted_payload_b64", "sha256", "byte_size"}
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    _, auth = login(fresh)
    prepared = gateway.handle_api(fresh, "POST", "/api/restore/prepare", body={
        "backup_id": envelope["backup_id"],
        "encrypted_payload_b64": envelope["encrypted_payload_b64"],
        "recovery_code": snapshot[2]["recovery_code"],
    }, auth_header=auth)
    assert prepared["status"] == "staged"
    assert not (fresh / "wiki" / "sample.md").exists()
    activated = gateway.handle_api(fresh, "POST", "/api/restore/activate", body={
        "restore_job_id": prepared["restore_job_id"], "approved": True,
    }, auth_header=auth)
    assert activated["status"] == "awaiting_host_readback"
    assert (fresh / "wiki" / "sample.md").read_text() == "Synthetic remembered context"


def test_download_requires_auth_owner_and_safe_path(snapshot, tmp_path):
    root, auth, _, _, record = snapshot
    params = {"backup_id": [record["backup_id"]]}
    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(root, "GET", "/api/backup/download", params)
    assert exc.value.status == 401
    _, other_auth = login(root)
    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(root, "GET", "/api/backup/download", params, auth_header=other_auth)
    assert exc.value.status == 404
    with pytest.raises(ValueError, match="Invalid backup_id"):
        gateway.handle_api(root, "GET", "/api/backup/download", {"backup_id": ["../../secret"]}, auth_header=auth)
    package = root / "state" / "vault" / "backups" / f"{record['backup_id']}.flowmory3"
    package.unlink()
    secret = tmp_path / "secret"
    secret.write_bytes(b"LWM3external")
    package.symlink_to(secret)
    with pytest.raises(ValueError, match="unsafe"):
        download(snapshot)


def test_prepare_jobs_are_independent_and_recheck_before_activation(snapshot):
    root, auth, _, _, _ = snapshot
    first, second = prepare(snapshot), prepare(snapshot)
    assert first["staged_dir"] != second["staged_dir"]
    from pathlib import Path
    staged_file = Path(first["staged_dir"]) / "wiki" / "sample.md"
    staged_file.write_text("tampered after verification")
    with pytest.raises(ValueError, match="Hash verification failed"):
        gateway.handle_api(root, "POST", "/api/restore/activate", body={
            "restore_job_id": first["restore_job_id"], "approved": True,
        }, auth_header=auth)
    assert (root / "wiki" / "sample.md").read_text() == "Synthetic remembered context"
    with pytest.raises(ValueError, match="approval"):
        gateway.handle_api(root, "POST", "/api/restore/activate", body={
            "restore_job_id": second["restore_job_id"],
        }, auth_header=auth)


def test_activation_is_bound_to_wallet_and_workspace(snapshot, tmp_path):
    root, auth, _, _, _ = snapshot
    prepared = prepare(snapshot)
    _, other_auth = login(root)
    body = {"restore_job_id": prepared["restore_job_id"], "approved": True}
    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(root, "POST", "/api/restore/activate", body=body, auth_header=other_auth)
    assert exc.value.status == 403
    # A valid token for the same wallet does not authorize a different data root.
    other_root = tmp_path / "other"
    other_root.mkdir()
    (other_root / "state").mkdir()
    (other_root / webauth.AUTH_FILE).write_bytes((root / webauth.AUTH_FILE).read_bytes())
    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(other_root, "POST", "/api/restore/activate", body=body, auth_header=auth)
    assert exc.value.status == 403


def test_prepare_requires_explicit_key_and_matching_package_identity(snapshot):
    root, auth, _, _, record = snapshot
    with pytest.raises(ValueError, match="Root key R is required"):
        gateway.handle_api(root, "POST", "/api/restore/prepare", body={"backup_id": record["backup_id"]}, auth_header=auth)
    envelope = download(snapshot)
    with pytest.raises(ValueError, match="identity"):
        prepare(snapshot, backup_id="bk_0000000000000000", encrypted_payload_b64=envelope["encrypted_payload_b64"])


def test_http_import_accepts_snapshot_above_ordinary_json_limit(snapshot, tmp_path):
    envelope = download(snapshot)
    fresh = tmp_path / "http-fresh"
    fresh.mkdir()
    _, auth = login(fresh)
    body = json.dumps({
        "backup_id": envelope["backup_id"],
        "encrypted_payload_b64": envelope["encrypted_payload_b64"],
        "recovery_code": snapshot[2]["recovery_code"],
        "padding": "x" * gateway.MAX_BODY_BYTES,
    })
    assert len(body) > gateway.MAX_BODY_BYTES
    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(fresh))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        connection.request("POST", "/api/restore/prepare", body=body, headers={
            "Content-Type": "application/json", "Authorization": auth,
        })
        response = connection.getresponse()
        result = json.loads(response.read())
        assert response.status == 200, result
        assert result["data"]["status"] == "staged"
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_import_size_is_checked_before_decoding(snapshot, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_BACKUP_BYTES", 128)

    def decode_must_not_run(*args, **kwargs):
        pytest.fail("Oversized base64 must be rejected before allocation/decoding")

    monkeypatch.setattr(gateway.base64, "b64decode", decode_must_not_run)
    with pytest.raises(ValueError, match="encrypted package limit"):
        prepare(snapshot, encrypted_payload_b64="A" * 176)


def test_import_checks_decoded_size_within_base64_rounding(snapshot, monkeypatch):
    # 128 and 129 bytes both occupy 172 base64 characters; length alone is insufficient.
    encoded_payload = base64.b64encode(b"x" * 129).decode("ascii")
    monkeypatch.setattr(gateway, "MAX_BACKUP_BYTES", 128)
    assert len(encoded_payload) == ((gateway.MAX_BACKUP_BYTES + 2) // 3) * 4
    with pytest.raises(ValueError, match="encrypted package limit"):
        prepare(snapshot, encrypted_payload_b64=encoded_payload)


def test_http_prepare_base64_request_limit_is_larger_than_binary_limit(snapshot, monkeypatch):
    root, auth, _, _, _ = snapshot
    envelope = download(snapshot)
    # Scale the same 16 MB/24 MB rule down for an inexpensive HTTP boundary test.
    monkeypatch.setattr(gateway, "MAX_BACKUP_BYTES", envelope["byte_size"])
    body = json.dumps({
        "backup_id": envelope["backup_id"],
        "encrypted_payload_b64": envelope["encrypted_payload_b64"],
        "recovery_code": snapshot[2]["recovery_code"],
    })
    assert gateway.MAX_BACKUP_BYTES < len(body) <= gateway.MAX_BACKUP_BYTES * 3 // 2
    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(root))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        connection.request("POST", "/api/restore/prepare", body=body, headers={
            "Content-Type": "application/json", "Authorization": auth,
        })
        response = connection.getresponse()
        result = json.loads(response.read())
        assert response.status == 200, result
        assert result["data"]["status"] == "staged"
        connection.close()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        connection.request("POST", "/api/restore/prepare", body="{}", headers={
            "Content-Type": "application/json", "Content-Length": str(gateway.MAX_BACKUP_BYTES * 3 // 2 + 1),
        })
        response = connection.getresponse()
        assert response.status == 413
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
