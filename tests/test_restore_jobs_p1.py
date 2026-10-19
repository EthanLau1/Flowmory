"""Durable restore job queries and explicit readback evidence boundaries."""
import json
import time
from datetime import datetime, timezone

import pytest

from flowmory import gateway, key_store, webauth


def _login(root):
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
def restore_fixture(tmp_path, monkeypatch):
    key_storage = {}
    monkeypatch.setattr(key_store, "_save_key_to_storage", lambda root, vid, key: key_storage.update({(root, vid): key}))
    monkeypatch.setattr(key_store, "_load_key_from_storage", lambda root, vid: key_storage.get((root, vid)))
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})

    root = tmp_path / "workspace"
    root.mkdir()
    wiki = root / "wiki"
    wiki.mkdir()
    (wiki / "sample.md").write_text("restored marker: Flowmory P1-1", encoding="utf-8")
    receipt_dir = root / "state" / "receipts" / "tools"
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "cursor.json").write_text(json.dumps({"tool_id": "cursor", "status": "configured"}))

    address, auth = _login(root)
    vault = key_store.create_vault(root)
    unlocked = key_store.unlock_vault(root, vault["vault_id"], session_wallet=address)
    backup = gateway.handle_api(root, "POST", "/api/backup/create", body={
        "vault_id": vault["vault_id"], "key_handle": unlocked["key_handle"],
    }, auth_header=auth)
    (wiki / "sample.md").write_text("current local content", encoding="utf-8")
    prepared = gateway.handle_api(root, "POST", "/api/restore/prepare", body={
        "backup_id": backup["backup_id"], "key_handle": unlocked["key_handle"],
    }, auth_header=auth)
    return root, auth, prepared


def test_restore_job_survives_gateway_registry_restart_and_can_resume(restore_fixture, monkeypatch):
    from flowmory import restore_activation

    root, auth, prepared = restore_fixture
    job_id = prepared["restore_job_id"]

    interrupted = restore_activation.load_job(root, job_id)
    interrupted.update({"status": "activating", "stage": "activating"})
    restore_activation.save_job(root, interrupted)

    # Simulate a fresh gateway process: durable job data is the source of truth.
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    jobs = gateway.handle_api(root, "GET", "/api/restore/jobs", auth_header=auth)
    assert [job["restore_job_id"] for job in jobs["jobs"]] == [job_id]
    assert "manifest" not in jobs["jobs"][0]
    staged = gateway.handle_api(root, "GET", f"/api/restore/jobs/{job_id}", auth_header=auth)
    assert staged["status"] == "staged"
    assert "manifest" in staged
    assert staged["evidence"]["manual_report"] is None
    assert staged["evidence"]["native_readback"] == {"verified": False, "evidence": None}

    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    activated = gateway.handle_api(root, "POST", "/api/restore/activate", body={
        "restore_job_id": job_id, "approved": True,
    }, auth_header=auth)
    assert activated["status"] == "awaiting_host_readback"
    assert (root / "wiki" / "sample.md").read_text(encoding="utf-8") == "restored marker: Flowmory P1-1"

    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    resumed = gateway.handle_api(root, "GET", f"/api/restore/jobs/{job_id}", auth_header=auth)
    assert resumed["status"] == "awaiting_host_readback"
    activation = resumed["evidence"]["history"]["activation_receipt"]
    assert activation["type"] == "historical_activation_receipt"
    assert activation["approved"] is True
    assert resumed["evidence"]["native_readback"]["verified"] is False


def test_user_supplied_receipt_or_proof_cannot_verify_restore(restore_fixture, monkeypatch):
    root, auth, prepared = restore_fixture
    job_id = prepared["restore_job_id"]
    gateway.handle_api(root, "POST", "/api/restore/activate", body={
        "restore_job_id": job_id, "approved": True,
    }, auth_header=auth)

    with pytest.raises(ValueError, match="cannot be supplied"):
        gateway.handle_api(root, "POST", "/api/restore/verify-readback", body={
            "restore_job_id": job_id,
            "tool_id": "cursor",
            "marker": "restored marker: Flowmory P1-1",
            "session_id": "manually-entered-session",
            "receipt": "manually-entered-receipt",
            "verified": True,
        }, auth_header=auth)

    # A normal human report is kept separately and still does not change status.
    report = gateway.handle_api(root, "POST", "/api/restore/verify-readback", body={
        "restore_job_id": job_id,
        "tool_id": "cursor",
        "marker": "restored marker: Flowmory P1-1",
        "session_id": "manually-entered-session",
    }, auth_header=auth)
    assert report["evidence_type"] == "manual_report"
    assert report["verified"] is False

    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    job = gateway.handle_api(root, "GET", f"/api/restore/jobs/{job_id}", auth_header=auth)
    assert job["status"] == "awaiting_host_readback"
    assert job["evidence"]["manual_report"]["session_id"] == "manually-entered-session"
    assert job["evidence"]["native_readback"] == {"verified": False, "evidence": None}
    assert job["evidence"]["history"]["activation_receipt"] is not None


def test_restore_job_query_is_owner_scoped(restore_fixture):
    root, _auth, prepared = restore_fixture
    _, other_auth = _login(root)

    assert gateway.handle_api(root, "GET", "/api/restore/jobs", auth_header=other_auth) == {"jobs": []}
    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(root, "GET", f"/api/restore/jobs/{prepared['restore_job_id']}", auth_header=other_auth)
    assert exc.value.status == 403


def test_restore_project_queries_and_binding_plans_are_owner_scoped(restore_fixture):
    from flowmory import project_id

    root, owner_auth, prepared = restore_fixture
    job_id = prepared["restore_job_id"]
    _, other_auth = _login(root)
    gateway.handle_api(root, "POST", "/api/restore/activate", body={
        "restore_job_id": job_id, "approved": True,
    }, auth_header=owner_auth)

    target = root / "projects" / "restored-project"
    (target / ".git").mkdir(parents=True)
    source_project_id = "git-restored-project"
    project_id.save_project_map(root, {str(target.resolve()): source_project_id})
    project_id.save_approved_project_map(root, {})

    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(root, "GET", "/api/restore/projects",
                           params={"restore_job_id": [job_id]}, auth_header=other_auth)
    assert exc.value.status == 403

    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(root, "POST", "/api/tools/plan", body={
            "tool_id": "codex", "project_path": str(target),
            "restore_job_id": job_id, "source_project_id": source_project_id,
        }, auth_header=other_auth)
    assert exc.value.status == 403

    plan = gateway.handle_api(root, "POST", "/api/tools/plan", body={
        "tool_id": "codex", "project_path": str(target),
        "restore_job_id": job_id, "source_project_id": source_project_id,
    }, auth_header=owner_auth)
    with pytest.raises(gateway.ApiError) as exc:
        gateway.handle_api(root, "POST", "/api/tools/apply", body={
            "plan_hash": plan["plan_hash"],
        }, auth_header=other_auth)
    assert exc.value.status == 403

    applied = gateway.handle_api(root, "POST", "/api/tools/apply", body={
        "plan_hash": plan["plan_hash"],
    }, auth_header=owner_auth)
    assert applied["restore_job_id"] == job_id


def test_local_restore_job_is_readable_in_a_new_local_session(tmp_path, monkeypatch):
    key_storage = {}
    monkeypatch.setattr(key_store, "_save_key_to_storage", lambda root, vid, key: key_storage.update({(root, vid): key}))
    monkeypatch.setattr(key_store, "_load_key_from_storage", lambda root, vid: key_storage.get((root, vid)))
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    monkeypatch.setattr(webauth, "_LOCAL_SESSIONS", {})

    root = tmp_path / "local-workspace"
    root.mkdir()
    (root / "wiki").mkdir()
    (root / "wiki" / "note.md").write_text("Local restore marker", encoding="utf-8")
    first_session = gateway.handle_api(root, "POST", "/api/auth/local", body={})
    first_auth = "Bearer " + first_session["token"]
    vault = key_store.create_vault(root)
    unlocked = key_store.unlock_vault(root, vault["vault_id"], session_wallet=first_session["wallet"])
    record = gateway.handle_api(root, "POST", "/api/backup/create", body={
        "vault_id": vault["vault_id"], "key_handle": unlocked["key_handle"],
    }, auth_header=first_auth)
    prepared = gateway.handle_api(root, "POST", "/api/restore/prepare", body={
        "backup_id": record["backup_id"], "key_handle": unlocked["key_handle"],
    }, auth_header=first_auth)

    # A new local login models the process-local session table being lost.
    monkeypatch.setattr(webauth, "_LOCAL_SESSIONS", {})
    second_session = gateway.handle_api(root, "POST", "/api/auth/local", body={})
    second_auth = "Bearer " + second_session["token"]
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {})
    result = gateway.handle_api(root, "GET", f"/api/restore/jobs/{prepared['restore_job_id']}", auth_header=second_auth)
    assert result["status"] == "staged"
    assert result["restore_job_id"] == prepared["restore_job_id"]


def test_native_readback_requires_callback_for_approved_directory_and_current_release(restore_fixture):
    from flowmory import capability_proof, memory_federation, project_id
    from flowmory.session_bridge import dispatch

    root, auth, prepared = restore_fixture
    job_id = prepared["restore_job_id"]
    gateway.handle_api(root, "POST", "/api/restore/activate", body={
        "restore_job_id": job_id, "approved": True,
    }, auth_header=auth)
    time.sleep(1.05)  # Proof receipts have second precision; require an unambiguous post-activation event.

    target = root / "projects" / "restored-project"
    (target / ".git").mkdir(parents=True)
    source_project_id = "git-restored-project"
    project_id.save_project_map(root, {str(target.resolve()): source_project_id})
    project_id.save_approved_project_map(root, {str(target.resolve()): source_project_id})
    binding_receipt = root / "state" / "receipts" / "tools" / "claude-code.json"
    binding_receipt.parent.mkdir(parents=True, exist_ok=True)
    binding_receipt.write_text(json.dumps({
        "tool_id": "claude-code", "restore_job_id": job_id,
        "source_project_id": source_project_id, "target_project_path": str(target.resolve()),
        "status": "configured", "verified": False,
        "bound_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds"),
    }), encoding="utf-8")
    time.sleep(1.05)  # The recorded native event must be unambiguously after the binding approval too.

    release = memory_federation.compile_federated_memory(root)["release_id"]
    started = dispatch(root, {
        "phase": "start", "tool": "claude-code", "project_path": str(target),
        "session_id": "native-session-after-restore", "source": "native-hook",
        "host_proof": {
            "integration": "claude-code-hook", "event": "SessionStart",
            "session_id": "native-session-after-restore",
        },
    }, trusted_host=True)
    assert started["verification_mode"] == "host-reported"
    assert started["read_receipt"]["status"] == "verified"
    event = json.loads((root / started["event"]["path"]).read_text(encoding="utf-8"))
    assert event["source"]["delivery"]["release_id"] == release
    assert event["source"]["kind"] == "native-hook"
    assert event["project_path"] == str(target.resolve())
    read_receipt, _ = capability_proof.latest_proof_receipts(
        root, tool="claude-code", expected_project_id=source_project_id,
    )
    assert read_receipt is not None
    assert read_receipt.operation_id == f"read:{event['event_id']}"
    assert memory_federation.load_published_memory(root)["release_id"] == release
    assert project_id.load_approved_project_map(root)[str(target.resolve())] == source_project_id

    detail = gateway.handle_api(root, "GET", f"/api/restore/jobs/{job_id}", auth_header=auth)
    native = detail["evidence"]["native_readback"]
    assert native["verified"] is True
    assert native["evidence"]["session_id"] == "native-session-after-restore"
    assert native["evidence"]["approved_directory"] == str(target.resolve())
    assert native["evidence"]["release_id"] == release

    project_id.save_approved_project_map(root, {})
    detail = gateway.handle_api(root, "GET", f"/api/restore/jobs/{job_id}", auth_header=auth)
    assert detail["evidence"]["native_readback"] == {"verified": False, "evidence": None}
    project_id.save_approved_project_map(root, {str(target.resolve()): source_project_id})

    pointer = root / memory_federation.RELEASE_PATH
    pointer.write_text(json.dumps({"schema_version": 1, "release_id": "release-missing", "path": "state/federation/releases/release-missing.json"}), encoding="utf-8")
    detail = gateway.handle_api(root, "GET", f"/api/restore/jobs/{job_id}", auth_header=auth)
    assert detail["evidence"]["native_readback"] == {"verified": False, "evidence": None}
