"""Shared contracts use only disposable synthetic roots and session material."""
import base64
import hashlib
import json
import struct
import sys
import time

import pytest

from flowmory import backup, gateway, key_store, webauth

SYSTEM_KEYRING = key_store._system_keyring

LEGACY = base64.b64decode('TFdNMwAAAAAAAAHreyJjcmVhdGVkX2F0IjoiMjAyNi0xMC0xNlQxMDoyODo1MCswODowMCIsImNyeXB0b19zdWl0ZSI6ImZsb3dtb3J5LWFlczI1Ni1nY20taGtkZi1zaGEyNTYtdjEiLCJkYXRhX2l2IjoiNDQ4YTJhOTkyYjM2ZWFmZTU0NDViNDNjIiwiZm9ybWF0X3ZlcnNpb24iOjMsImtleV92ZXJzaW9uIjoxLCJwYXJlbnRfc25hcHNob3RfaWQiOm51bGwsInBheWxvYWRfYnl0ZXMiOjE2LCJzZXF1ZW5jZSI6MSwic25hcHNob3RfaWQiOiJia18wMTIzNDU2Nzg5YWJjZGVmIiwidmF1bHRfaWQiOiJzeW50aGV0aWMtdmF1bHQiLCJ3cmFwX2l2IjoiOTI3MjUwZjY3MDhmZWQyZmY4N2ExY2ZkIiwid3JhcF9zYWx0IjoiOTZkN2ZhZTk4ZTRmYzkzM2YwNWM1ZWZmNmE2MzBkYmIiLCJ3cmFwcGVkX2RhdGFfa2V5IjoiNWY2NTZmOTg3MDdkYTk3YWRjOTU4Y2QyZTRiNjJlZTg1YTA1MzI3NGFkOWE0ZWFhMzFmOTFjOTQ2MjY0ZjhlYjIxODQ0ZWU3OTk2NzQyNzIwMDU2N2E5MzU2OWZlMThhIn1LWuEb27TgZ6MbZZC1eErNsEAJqurFmeEF9G14VjGeQg==')


def test_wallet_session_has_common_principal_envelope(tmp_path):
    token = "synthetic-wallet-token"
    webauth._save(tmp_path, {"nonces": {}, "sessions": {
        hashlib.sha256(token.encode()).hexdigest(): {"wallet": "synthetic-wallet", "exp": time.time() + 60}}})
    session = webauth.handle_me(tmp_path, auth_header="Bearer " + token)
    assert session["kind"] == "wallet"
    assert session["principal"] == session["wallet"] == "synthetic-wallet"


def test_keychain_failure_never_creates_fallback_key_file(tmp_path, monkeypatch):
    if hasattr(key_store, "_system_keyring"):
        monkeypatch.setattr(key_store, "_system_keyring", SYSTEM_KEYRING)
    monkeypatch.setitem(sys.modules, "keyring", None)
    monkeypatch.setitem(sys.modules, "keyring.backends", None)
    monkeypatch.setitem(sys.modules, "keyring.backends.macOS", None)
    with pytest.raises(RuntimeError, match="Keychain"):
        key_store.create_vault(tmp_path)
    assert not (tmp_path / "state/vaults/.keychain.json").exists()


def test_readback_report_cannot_complete_without_native_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(webauth, "handle_me", lambda *args, **kwargs: {"wallet": "owner", "kind": "wallet"})
    job_id = "rst_0123456789abcdef"
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {job_id: {
        "restore_job_id": job_id, "status": "awaiting_host_readback", "_root": str(tmp_path.resolve()),
        "_wallet": "owner", "_session_kind": "wallet"}})
    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki/memory.md").write_text("SYNTHETIC_MARKER")
    receipt = tmp_path / "state/receipts/tools/codex.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("{}")
    result = gateway.handle_api(tmp_path, "POST", "/api/restore/verify-readback", body={
        "restore_job_id": job_id, "tool_id": "codex", "session_id": "caller-report", "marker": "SYNTHETIC_MARKER"})
    assert result["status"] == "awaiting_host_readback"
    assert result["verified"] is False


def test_readback_report_rejects_another_session_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(webauth, "handle_me", lambda *args, **kwargs: {"wallet": "intruder", "kind": "wallet"})
    job_id = "rst_1122334455667788"
    monkeypatch.setattr(gateway, "_RESTORE_JOBS", {job_id: {
        "restore_job_id": job_id, "status": "awaiting_host_readback", "_root": str(tmp_path.resolve()),
        "_wallet": "owner", "_session_kind": "wallet"}})
    with pytest.raises(gateway.ApiError) as raised:
        gateway.handle_api(tmp_path, "POST", "/api/restore/verify-readback", body={"restore_job_id": job_id})
    assert raised.value.code == "E_RESTORE_OWNER"


def test_new_snapshot_declares_product_and_roundtrips():
    package, header = backup.encrypt_format3(b"synthetic new", b"r" * 32,
        vault_id="synthetic-vault", snapshot_id="bk_0123456789abcdef")
    assert header["product"] == "flowmory"
    assert backup.decrypt_format3(package, b"r" * 32)[0] == b"synthetic new"


def test_foreign_product_header_is_rejected_before_decryption():
    package, header = backup.encrypt_format3(b"synthetic new", b"r" * 32,
        vault_id="synthetic-vault", snapshot_id="bk_0123456789abcdef")
    length = struct.unpack(">Q", package[4:12])[0]
    header["product"] = "foreign-product"
    encoded = json.dumps(header, separators=(",", ":"), sort_keys=True).encode()
    foreign = package[:4] + struct.pack(">Q", len(encoded)) + encoded + package[12 + length:]
    with pytest.raises(ValueError, match="product"):
        backup.decrypt_format3(foreign, b"r" * 32)


def test_unmarked_historical_snapshot_remains_readable():
    assert backup.decrypt_format3(LEGACY, b"r" * 32)[0] == b"synthetic legacy"


def test_foreign_outer_format_is_rejected_before_restore(tmp_path, monkeypatch):
    monkeypatch.setattr(webauth, "handle_me", lambda *args, **kwargs: {"wallet": "owner", "kind": "wallet"})
    with pytest.raises(ValueError, match="format"):
        gateway.handle_api(tmp_path, "POST", "/api/restore/prepare", body={
            "backup_id": "bk_0123456789abcdef", "format": "foreign-format3-v1", "recovery_code": key_store.encode_recovery_code(b"r" * 32),
            "encrypted_payload_b64": base64.b64encode(LEGACY).decode()})
