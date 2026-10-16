from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading

import pytest

from flowmory import gateway, local_tools, webauth


def wallet_identity():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    value = int.from_bytes(raw, "big")
    text = ""
    while value:
        value, digit = divmod(value, 58)
        text = webauth._BASE58[digit] + text
    return key, "1" * (len(raw) - len(raw.lstrip(b"\0"))) + text


@pytest.fixture
def identity():
    pytest.importorskip("cryptography")
    return wallet_identity()


def test_signature_session_logout_and_no_plaintext_token(tmp_path, identity):
    key, address = identity
    nonce = webauth.handle_wallet_nonce(tmp_path, {"address": address})["nonce"]
    body = {"address": address, "nonce": nonce, "signature": key.sign(nonce.encode()).hex()}
    session = webauth.handle_wallet_verify(tmp_path, body)
    header = "Bearer " + session["token"]
    assert webauth.handle_me(tmp_path, auth_header=header) == {"wallet": address, "principal": address, "kind": "wallet"}
    stored = tmp_path / webauth.AUTH_FILE
    assert session["token"] not in stored.read_text()
    assert stored.stat().st_mode & 0o777 == 0o600
    with pytest.raises(gateway.ApiError):
        webauth.handle_wallet_verify(tmp_path, body)
    webauth.handle_logout(tmp_path, auth_header=header)
    with pytest.raises(gateway.ApiError):
        webauth.handle_me(tmp_path, auth_header=header)


def test_forged_signature_does_not_consume_challenge(tmp_path, identity):
    key, address = identity
    nonce = webauth.handle_wallet_nonce(tmp_path, {"address": address})["nonce"]
    impostor, _ = wallet_identity()
    body = {"address": address, "nonce": nonce, "signature": impostor.sign(nonce.encode()).hex()}
    with pytest.raises(gateway.ApiError, match="Invalid wallet signature"):
        webauth.handle_wallet_verify(tmp_path, body)
    body["signature"] = key.sign(nonce.encode()).hex()
    assert webauth.handle_wallet_verify(tmp_path, body)["wallet"] == address


def test_expired_and_replaced_challenges(tmp_path, identity, monkeypatch):
    key, address = identity
    nonce = webauth.handle_wallet_nonce(tmp_path, {"address": address})["nonce"]
    body = {"address": address, "nonce": nonce, "signature": key.sign(nonce.encode()).hex()}
    webauth.handle_wallet_nonce(tmp_path, {"address": address})
    with pytest.raises(gateway.ApiError):
        webauth.handle_wallet_verify(tmp_path, body)
    now = webauth.time.time()
    monkeypatch.setattr(webauth.time, "time", lambda: now + 1000)
    with pytest.raises(gateway.ApiError):
        webauth.handle_wallet_verify(tmp_path, body)


def test_concurrent_replay_issues_only_one_session(tmp_path, identity):
    key, address = identity
    nonce = webauth.handle_wallet_nonce(tmp_path, {"address": address})["nonce"]
    body = {"address": address, "nonce": nonce, "signature": key.sign(nonce.encode()).hex()}
    def attempt(_):
        try:
            return webauth.handle_wallet_verify(tmp_path, body)
        except gateway.ApiError:
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(result is not None for result in pool.map(attempt, range(4))) == 1


def test_missing_verifier_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(webauth, "verifier_available", lambda: False)
    with pytest.raises(gateway.ApiError) as exc:
        webauth.handle_wallet_nonce(tmp_path, {"address": "1" * 32})
    assert exc.value.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert not (tmp_path / webauth.AUTH_FILE).exists()


def test_manual_registration_is_persistent_but_not_fake_integration(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    custom = home / "CustomTool"
    custom.mkdir()
    row = local_tools.register(tmp_path, str(custom), home=home)
    assert row["resolved_path"] == str(custom)
    assert row["management_status"] == "pending_adapter"
    assert row["matched_tools"] == []
    local_tools.register(tmp_path, str(custom), home=home)
    assert len(local_tools._load(tmp_path)) == 1
    known = local_tools.register(tmp_path, "Codex", home=home)
    assert known["matched_tools"] == ["codex"]
    app = local_tools.register(tmp_path, "Codex App", home=home)
    assert app["matched_tools"] == ["codex-app"]
    assert known["management_status"] in {"recognized_unverified", "configured"}
    assert not (tmp_path / "state/tool-registry.json").exists()


@pytest.mark.parametrize("value", ["", "does-not-exist-tool", "foo/bar", "bad\nname", "x" * 2049])
def test_invalid_manual_inputs_do_not_persist(tmp_path, value):
    with pytest.raises(ValueError):
        local_tools.register(tmp_path, value, home=tmp_path)
    assert not (tmp_path / local_tools.MANUAL_FILE).exists()


def test_only_new_product_routes_are_active(tmp_path):
    for path in ["/api/teams", "/api/subscription", "/api/projects", "/api/context", "/api/candidates",
                 "/api/auth/login", "/api/auth/register", "/api/solana/purchase", "/api/backup/bundle"]:
        with pytest.raises(KeyError):
            gateway._dispatch(tmp_path, "GET", path, {}, None)
        with pytest.raises(KeyError):
            gateway._dispatch(tmp_path, "POST", path, {}, {})
    for path in ["/api/backup/create", "/api/backup/restore"]:
        with pytest.raises(gateway.ApiError) as exc:
            gateway._dispatch(tmp_path, "POST", path, {}, {})
        assert exc.value.status == HTTPStatus.UNAUTHORIZED


def test_logged_in_backup_requires_signature_and_creates_real_backup(tmp_path, identity):
    key, address = identity
    nonce = webauth.handle_wallet_nonce(tmp_path, {"address": address})["nonce"]
    session = webauth.handle_wallet_verify(tmp_path, {
        "address": address, "nonce": nonce, "signature": key.sign(nonce.encode()).hex(),
    })
    auth_header = "Bearer " + session["token"]
    with pytest.raises(ValueError):
        gateway._dispatch(tmp_path, "POST", "/api/backup/create", {}, {}, auth_header)
    with pytest.raises(gateway.ApiError) as restore_error:
        gateway._dispatch(tmp_path, "POST", "/api/backup/restore", {}, {}, auth_header)
    assert restore_error.value.status == HTTPStatus.FORBIDDEN
    assert restore_error.value.code == "E_STAGED_RESTORE_REQUIRED"

    from flowmory.backup import get_derivation_message
    msg = get_derivation_message(address)
    sig_hex = key.sign(msg.encode()).hex()
    record = gateway._dispatch(tmp_path, "POST", "/api/backup/create", {}, {"signature": sig_hex}, auth_header)
    assert record["backup_id"].startswith("bk_")
    assert record["wallet"] == address
    assert record["byte_size"] > 0
    backups = gateway._dispatch(tmp_path, "GET", "/api/backup/list", {}, None, auth_header)
    assert len(backups) == 1
    assert backups[0]["backup_id"] == record["backup_id"]


def test_http_rejects_cross_origin_non_json_large_body_and_dns_rebinding(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for headers, expected in [
            ({"Origin": "https://evil.example", "Content-Type": "application/json"}, 403),
            ({"Content-Type": "text/plain"}, 415),
            ({"Host": "evil.example", "Content-Type": "application/json"}, 403),
            ({"Content-Type": "application/json", "Content-Length": "17000"}, 413),
        ]:
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            connection.request("POST", "/api/tools/register", body="{}", headers=headers)
            response = connection.getresponse()
            assert response.status == expected
            assert not json.loads(response.read())["ok"]
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert not (tmp_path / local_tools.MANUAL_FILE).exists()


def test_remote_gateway_bind_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="loopback"):
        gateway.serve_gateway(tmp_path, host="0.0.0.0")


def test_legacy_wiki_server_cannot_start(tmp_path):
    from flowmory.dashboard import serve_wiki
    from flowmory.cli import app
    from typer.testing import CliRunner
    with pytest.raises(ValueError, match="archived"):
        serve_wiki(tmp_path)
    result = CliRunner().invoke(app, ["serve", str(tmp_path)])
    assert result.exit_code == 2
    assert "archived" in result.stdout
    out = tmp_path / "should-not-exist.html"
    result = CliRunner().invoke(app, ["dashboard", str(tmp_path), "--serve", "--out", str(out)])
    assert result.exit_code == 2
    assert not out.exists()
