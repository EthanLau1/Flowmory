"""Session/key lifecycle regressions with synthetic OS storage and real API handlers."""
import time
import threading
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor

import pytest

from flowmory import gateway, key_store, restore_activation, webauth
from tests.test_local_backup import http_api
from tests.test_snapshot_download import login
from tests.test_two_entry_gateway import wallet_identity


@pytest.fixture(autouse=True)
def isolated_keys(monkeypatch):
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setattr(webauth, "_LOCAL_SESSIONS", {})
    yield
    for handle in list(key_store._SESSION_KEYS):
        key_store.lock_vault(handle)


def call(root, path, auth, body=None):
    return gateway.handle_api(root, "POST", path, body=body or {}, auth_header=auth)


def session(root, kind):
    if kind == "wallet":
        return login(root)[1]
    return "Bearer " + webauth.handle_local(root, {})["token"]


@pytest.mark.parametrize("kind", ["local", "wallet"])
def test_backend_logout_clears_every_handle_from_that_session(tmp_path, kind):
    auth = session(tmp_path, kind)
    vault = call(tmp_path, "/api/vault/setup", auth)
    handles = [call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"] for _ in range(2)]
    other_auth = session(tmp_path, kind)
    other = call(tmp_path, "/api/vault/unlock", other_auth, vault)["key_handle"]
    call(tmp_path, "/api/auth/logout", auth)
    for handle in handles:
        with pytest.raises(ValueError, match="expired key handle"):
            key_store.get_root_key(handle)
    assert key_store.get_root_key(other)
    assert call(tmp_path, "/api/auth/logout", auth) == {"ok": True}


@pytest.mark.parametrize("kind", ["local", "wallet"])
def test_expired_authentication_releases_key_and_reports_locked(tmp_path, kind, monkeypatch):
    auth = session(tmp_path, kind)
    vault = call(tmp_path, "/api/vault/setup", auth)
    handle = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    future = time.time() + 3601
    monkeypatch.setattr(webauth.time, "time", lambda: future)
    with pytest.raises(gateway.ApiError) as error:
        webauth.handle_me(tmp_path, auth_header=auth)
    assert error.value.status == 401
    assert handle not in key_store._SESSION_KEYS
    assert not key_store.get_vault_status(tmp_path)["unlocked"]


def test_expiration_removes_idle_key_without_another_request(tmp_path, monkeypatch):
    monkeypatch.setattr(webauth, "SESSION_TTL", 0.2)
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)
    handle = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    deadline = time.monotonic() + 2
    # Inspect cache membership only: no cleanup/read API may trigger eviction.
    while handle in key_store._SESSION_KEYS and time.monotonic() < deadline:
        time.sleep(0.01)
    assert handle not in key_store._SESSION_KEYS


def test_unlock_near_session_expiry_does_not_restart_its_lifetime(tmp_path, monkeypatch):
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)
    digest = webauth.hashlib.sha256(auth[7:].encode()).hexdigest()
    webauth._LOCAL_SESSIONS[digest]["exp"] = time.time() + 0.2
    handle = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    deadline = time.monotonic() + 2
    while handle in key_store._SESSION_KEYS and time.monotonic() < deadline:
        time.sleep(0.01)
    assert handle not in key_store._SESSION_KEYS


def test_logout_for_wrong_workspace_does_not_revoke_original_key(tmp_path):
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)
    handle = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    with pytest.raises(gateway.ApiError):
        call(tmp_path / "other", "/api/auth/logout", auth)
    assert key_store.get_root_key(handle)


def test_explicit_lock_still_removes_only_the_requested_handle(tmp_path):
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)
    first = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    second = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    call(tmp_path, "/api/vault/lock", auth, {"key_handle": first})
    with pytest.raises(ValueError, match="expired key handle"):
        key_store.get_root_key(first)
    assert key_store.get_root_key(second)


def test_same_wallet_tokens_have_independent_logout_cleanup(tmp_path):
    private, address = wallet_identity()

    def signed_session():
        nonce = webauth.handle_wallet_nonce(tmp_path, {"address": address})["nonce"]
        result = webauth.handle_wallet_verify(tmp_path, {
            "address": address, "nonce": nonce, "signature": private.sign(nonce.encode()).hex()})
        return "Bearer " + result["token"]

    first, second = signed_session(), signed_session()
    vault = call(tmp_path, "/api/vault/setup", first)
    first_key = call(tmp_path, "/api/vault/unlock", first, vault)["key_handle"]
    second_key = call(tmp_path, "/api/vault/unlock", second, vault)["key_handle"]
    call(tmp_path, "/api/auth/logout", first)
    with pytest.raises(ValueError, match="expired key handle"):
        key_store.get_root_key(first_key)
    assert key_store.get_root_key(second_key)
    assert webauth.handle_me(tmp_path, auth_header=second)["wallet"] == address


@pytest.mark.parametrize("first_check", ["read", "status"])
def test_direct_unlock_has_finite_ttl_and_status_cannot_reuse_expired_key(
    tmp_path, monkeypatch, first_check,
):
    vault = key_store.create_vault(tmp_path)
    handle = key_store.unlock_vault(tmp_path, vault["vault_id"])["key_handle"]
    assert key_store.get_root_key(handle)
    future = time.monotonic() + 3601
    monkeypatch.setattr(key_store.time, "monotonic", lambda: future)
    if first_check == "status":
        assert not key_store.get_vault_status(tmp_path)["unlocked"]
    with pytest.raises(ValueError, match="expired key handle"):
        key_store.get_root_key(handle)
    assert not key_store.get_vault_status(tmp_path)["unlocked"]


def test_session_only_recovery_key_is_also_revoked_on_logout(tmp_path, monkeypatch):
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)

    def unavailable(*args):
        raise key_store.KeyStorageUnavailable("Synthetic unavailable storage")

    monkeypatch.setattr(key_store, "_load_key_from_storage", unavailable)
    unlocked = call(tmp_path, "/api/vault/unlock", auth, vault)
    assert unlocked["key_storage"] == "session-only"
    call(tmp_path, "/api/auth/logout", auth)
    with pytest.raises(ValueError, match="expired key handle"):
        key_store.get_root_key(unlocked["key_handle"])


def test_session_expiring_during_keychain_read_cannot_create_a_cached_key(tmp_path, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(webauth.time, "time", lambda: clock[0])
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)
    original = key_store._load_key_from_storage

    def delayed_read(root, vault_id):
        clock[0] += 3601
        return original(root, vault_id)

    monkeypatch.setattr(key_store, "_load_key_from_storage", delayed_read)
    with pytest.raises(ValueError, match="Session expired"):
        call(tmp_path, "/api/vault/unlock", auth, {"vault_id": vault["vault_id"]})
    assert not key_store._SESSION_KEYS


def test_logout_racing_with_unlock_cannot_leave_a_key_for_the_revoked_session(
    tmp_path, monkeypatch,
):
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)
    storage_reading = threading.Event()
    allow_storage_read = threading.Event()
    logout_waiting = threading.Event()
    role = threading.local()
    underlying_lock = threading.RLock()

    class TrackingLock:
        def __enter__(self):
            if getattr(role, "name", None) == "logout":
                logout_waiting.set()
            underlying_lock.acquire()

        def __exit__(self, *args):
            underlying_lock.release()

    original = key_store._load_key_from_storage

    def delayed_read(root, vault_id):
        storage_reading.set()
        assert allow_storage_read.wait(timeout=2)
        return original(root, vault_id)

    monkeypatch.setattr(webauth, "_LOCK", TrackingLock())
    # Isolate the session/key guard from the gateway's broader runtime guard.
    monkeypatch.setattr(restore_activation, "guard", lambda root: nullcontext())
    monkeypatch.setattr(key_store, "_load_key_from_storage", delayed_read)

    def unlock():
        role.name = "unlock"
        return call(tmp_path, "/api/vault/unlock", auth, vault)

    def logout():
        role.name = "logout"
        return call(tmp_path, "/api/auth/logout", auth)

    with ThreadPoolExecutor(max_workers=2) as executor:
        unlock_result = executor.submit(unlock)
        assert storage_reading.wait(timeout=2)
        logout_result = executor.submit(logout)
        assert logout_waiting.wait(timeout=2)
        assert not logout_result.done()
        allow_storage_read.set()
        handle = unlock_result.result(timeout=2)["key_handle"]
        assert logout_result.result(timeout=2) == {"ok": True}

    with pytest.raises(ValueError, match="expired key handle"):
        key_store.get_root_key(handle)


@pytest.mark.parametrize("failed_operation", ["_load", "_save"])
def test_wallet_logout_storage_failure_still_releases_cached_keys(
    tmp_path, monkeypatch, failed_operation,
):
    auth = session(tmp_path, "wallet")
    vault = call(tmp_path, "/api/vault/setup", auth)
    first = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    latest = call(tmp_path, "/api/vault/unlock", auth, vault)["key_handle"]
    other_auth = session(tmp_path, "wallet")
    other = call(tmp_path, "/api/vault/unlock", other_auth, vault)["key_handle"]
    # Match the UI: lock its current handle before requesting session logout.
    call(tmp_path, "/api/vault/lock", auth, {"key_handle": latest})

    def unavailable(*args):
        raise OSError("Synthetic auth storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(webauth, failed_operation, unavailable)
        with pytest.raises(OSError, match="Synthetic auth storage"):
            call(tmp_path, "/api/auth/logout", auth)
    with pytest.raises(ValueError, match="expired key handle"):
        key_store.get_root_key(first)
    assert key_store.get_root_key(other)
    # Persistence failure is still an error; do not falsely report revoked auth.
    assert webauth.handle_me(tmp_path, auth_header=auth)["kind"] == "wallet"


def test_real_http_logout_clears_repeated_unlocks_and_rejects_old_auth(tmp_path):
    with http_api(tmp_path) as request:
        status, access = request("POST", "/api/auth/local", {})
        assert status == 200
        token = access["token"]
        status, vault = request("POST", "/api/vault/setup", {}, token)
        assert status == 200
        handles = []
        for _ in range(2):
            status, unlocked = request("POST", "/api/vault/unlock", vault, token)
            assert status == 200
            handles.append(unlocked["key_handle"])
        status, _ = request("POST", "/api/auth/logout", {}, token)
        assert status == 200
        for handle in handles:
            with pytest.raises(ValueError, match="expired key handle"):
                key_store.get_root_key(handle)
        status, _ = request("GET", "/api/auth/me", token=token)
        assert status == 401
        status, state = request("GET", "/api/vault/status")
        assert status == 200 and not state["unlocked"]


def test_waiting_for_key_lock_cannot_extend_authentication_expiry(tmp_path, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(webauth.time, "time", lambda: clock[0])
    auth = session(tmp_path, "local")
    vault = call(tmp_path, "/api/vault/setup", auth)
    lock = threading.RLock()
    waiting = threading.Event()

    class NotifyingLock:
        def __enter__(self):
            waiting.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(key_store, "_KEY_LOCK", NotifyingLock())
    with ThreadPoolExecutor(max_workers=1) as executor:
        with lock:
            result = executor.submit(call, tmp_path, "/api/vault/unlock", auth,
                                     {"vault_id": vault["vault_id"]})
            assert waiting.wait(timeout=2)
            clock[0] += 3601
        with pytest.raises(ValueError, match="Session expired"):
            result.result(timeout=2)
    assert not key_store._SESSION_KEYS
