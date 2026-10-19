import io
import json
import secrets
import tarfile
from http import HTTPStatus
import pytest

from flowmory import backup, gateway, key_store, webauth


def make_wallet_auth(root):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    value = int.from_bytes(raw, "big")
    text = ""
    while value:
        value, digit = divmod(value, 58)
        text = webauth._BASE58[digit] + text
    address = "1" * (len(raw) - len(raw.lstrip(b"\0"))) + text
    nonce = webauth.handle_wallet_nonce(root, {"address": address})["nonce"]
    session = webauth.handle_wallet_verify(root, {
        "address": address, "nonce": nonce, "signature": priv.sign(nonce.encode()).hex(),
    })
    return address, "Bearer " + session["token"]


def test_concurrent_capture_is_frozen(tmp_path):
    """Test that single-pass read guarantees bundle hashes match tar contents."""
    root = tmp_path / "data_root"
    wiki_dir = root / "wiki"
    wiki_dir.mkdir(parents=True, exist_ok=True)
    doc = wiki_dir / "doc.md"
    doc.write_text("initial frozen content", encoding="utf-8")

    bundle = backup.create_backup_bundle(root)
    # Concurrently mutate file on disk after bundle creation
    doc.write_text("concurrently mutated disk content", encoding="utf-8")

    # Verify tar content has initial frozen content matching manifest
    bio = io.BytesIO(bundle["tar_bytes"])
    with tarfile.open(fileobj=bio, mode="r:gz") as tar:
        extracted = tar.extractfile("wiki/doc.md").read().decode("utf-8")
        assert extracted == "initial frozen content"
        manifest_data = json.loads(tar.extractfile(backup.MANIFEST_FILENAME).read().decode("utf-8"))
        assert manifest_data["file_hashes"]["wiki/doc.md"] == bundle["manifest"]["file_hashes"]["wiki/doc.md"]


def test_key_overwrite_protection(tmp_path):
    """Test that mismatched recovery codes cannot overwrite existing stored keys."""
    root = tmp_path / "data_root"
    root.mkdir()
    vault = key_store.create_vault(root)
    vault_id = vault["vault_id"]
    original_code = vault["recovery_code"]

    # Generate a different valid recovery code
    different_R = secrets.token_bytes(32)
    different_code = key_store.encode_recovery_code(different_R)

    # Attempting to unlock with mismatched recovery code must fail
    with pytest.raises(ValueError):
        key_store.unlock_vault(root, vault_id, recovery_code=different_code)

    # Stored key must remain intact and unlock with original code
    unlocked = key_store.unlock_vault(root, vault_id, recovery_code=original_code)
    assert unlocked["key_state"] == "unlocked"


def test_sensitive_endpoints_require_admin_session(tmp_path):
    """Verify that vault and restore endpoints fail without a valid authenticated session."""
    root = tmp_path / "data_root"
    root.mkdir()

    # /api/vault/setup without auth must raise ApiError UNAUTHORIZED
    with pytest.raises(gateway.ApiError) as exc:
        gateway._dispatch(root, "POST", "/api/vault/setup", {}, {}, auth_header="")
    assert exc.value.status == HTTPStatus.UNAUTHORIZED

    # /api/restore/prepare without auth must raise ApiError UNAUTHORIZED
    with pytest.raises(gateway.ApiError) as exc:
        gateway._dispatch(root, "POST", "/api/restore/prepare", {}, {"backup_id": "bk_test"}, auth_header="")
    assert exc.value.status == HTTPStatus.UNAUTHORIZED


def test_unmanifested_files_rejected_in_restore(tmp_path):
    """Verify that archives with unmanifested injected files are rejected."""
    root = tmp_path / "data_root"
    wiki_dir = root / "wiki"
    wiki_dir.mkdir(parents=True, exist_ok=True)
    (wiki_dir / "doc.md").write_text("clean content", encoding="utf-8")

    address, auth_header = make_wallet_auth(root)
    vault = key_store.create_vault(root)
    unlocked = key_store.unlock_vault(root, vault["vault_id"], session_wallet=address)

    # Create backup bundle
    bundle = backup.create_backup_bundle(root)
    # Inject an unmanifested rogue file into tar
    bio_in = io.BytesIO(bundle["tar_bytes"])
    bio_out = io.BytesIO()
    with tarfile.open(fileobj=bio_in, mode="r:gz") as tar_in:
        with tarfile.open(fileobj=bio_out, mode="w:gz") as tar_out:
            for member in tar_in.getmembers():
                tar_out.addfile(member, tar_in.extractfile(member))
            # Inject rogue file
            rogue_ti = tarfile.TarInfo(name="wiki/rogue_backdoor.sh")
            rogue_bytes = b"echo hacked"
            rogue_ti.size = len(rogue_bytes)
            rogue_ti.mtime = 1000
            rogue_ti.mode = 0o755
            tar_out.addfile(rogue_ti, io.BytesIO(rogue_bytes))

    rogue_tar = bio_out.getvalue()
    R = key_store.get_root_key(unlocked["key_handle"], session_wallet=address)
    backup_id = "bk_" + secrets.token_hex(8)
    rogue_pkg, _ = backup.encrypt_format3(rogue_tar, R, vault_id=vault["vault_id"], snapshot_id=backup_id)

    vault_dir = root / "state" / "vault" / "backups"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / f"{backup_id}.flowmory3").write_bytes(rogue_pkg)
    (root / "state" / "vault" / "backup-index.json").write_text(
        json.dumps([{"backup_id": backup_id, "wallet": address}]), encoding="utf-8"
    )

    # Prepare must reject unmanifested file
    with pytest.raises(ValueError, match="unmanifested file"):
        gateway._dispatch(
            root,
            "POST",
            "/api/restore/prepare",
            {},
            {"backup_id": backup_id, "key_handle": unlocked["key_handle"]},
            auth_header=auth_header,
        )


def test_host_readback_proof_cannot_be_forged(tmp_path):
    """Verify that /api/restore/verify-readback enforces state, parameters, receipt, and marker."""
    root = tmp_path / "data_root"
    root.mkdir()
    address, auth_header = make_wallet_auth(root)

    # Calling with empty or invalid job ID
    with pytest.raises(ValueError, match="Invalid or missing"):
        gateway._dispatch(
            root,
            "POST",
            "/api/restore/verify-readback",
            {},
            {"restore_job_id": "rst_nonexistent"},
            auth_header=auth_header,
        )

    # Create dummy job in staged state (not yet activated)
    job_id = "rst_0123456789abcdef"
    gateway._RESTORE_JOBS[job_id] = {"restore_job_id": job_id, "status": "staged", "_root": str(root.resolve()), "_wallet": address}
    with pytest.raises(ValueError, match="not awaiting host readback"):
        gateway._dispatch(
            root,
            "POST",
            "/api/restore/verify-readback",
            {},
            {"restore_job_id": job_id, "tool_id": "cursor", "marker": "test", "session_id": "s1"},
            auth_header=auth_header,
        )

    # Advance to awaiting_host_readback, but without marker existing in data
    gateway._RESTORE_JOBS[job_id]["status"] = "awaiting_host_readback"
    with pytest.raises(ValueError, match="does not exist in restored data"):
        gateway._dispatch(
            root,
            "POST",
            "/api/restore/verify-readback",
            {},
            {"restore_job_id": job_id, "tool_id": "cursor", "marker": "nonexistent_marker", "session_id": "s1"},
            auth_header=auth_header,
        )


def test_remote_backup_truthful_failure(tmp_path):
    """Verify remote mode without configured remote storage fails truthfully with no fake tx."""
    root = tmp_path / "data_root"
    root.mkdir()
    address, auth_header = make_wallet_auth(root)
    vault = key_store.create_vault(root)
    unlocked = key_store.unlock_vault(root, vault["vault_id"], session_wallet=address)

    with pytest.raises(gateway.ApiError) as exc:
        gateway._dispatch(
            root,
            "POST",
            "/api/backup/create",
            {},
            {"mode": "remote", "vault_id": vault["vault_id"], "key_handle": unlocked["key_handle"]},
            auth_header=auth_header,
        )
    assert exc.value.status == HTTPStatus.BAD_GATEWAY
