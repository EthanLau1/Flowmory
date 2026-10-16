"""Run the reviewer check as a fresh process with real HTTP and crypto."""
import runpy
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/review-check.py"


def test_review_check_without_wallet_extension_or_ai_account():
    result = subprocess.run([sys.executable, str(SCRIPT)], check=False, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    for expected in ("PASS: Synthetic review", "PASS: Signed HTTP session", "PASS: Format 3 export",
                     "PASS: Wrong recovery code rejected", "PASS: Tampered package rejected",
                     "PASS: Activation without approval rejected", "PASS: Restored content hash matches"):
        assert expected in result.stdout
    assert "Native host readback remains unverified" in result.stdout
    assert "LWM1-" not in result.stdout + result.stderr
    assert "Bearer " not in result.stdout + result.stderr


def test_review_check_rejects_non_temporary_storage():
    result = subprocess.run([sys.executable, str(SCRIPT), "--base-dir", "/"],
                            check=False, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert "under /private/tmp" in result.stdout + result.stderr


def test_review_check_fails_if_service_stops_enforcing_activation_approval(monkeypatch, capsys):
    from flowmory import gateway, key_store

    script = runpy.run_path(str(SCRIPT))
    dispatch = gateway._dispatch

    def broken_approval(root, method, path, params, body, auth_header=""):
        if path == "/api/restore/activate" and isinstance(body, dict) and "approved" not in body:
            body = {**body, "approved": True}
        return dispatch(root, method, path, params, body, auth_header)

    monkeypatch.setattr(gateway, "_dispatch", broken_approval)
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    assert script["main"]() == 1
    output = capsys.readouterr()
    assert "FAIL:" in output.err
    assert "PASS: Restored content hash matches" not in output.out


def test_review_check_never_loads_an_inherited_external_contract(monkeypatch, tmp_path):
    from flowmory import behavior_contract, key_store

    external = tmp_path / "external-contract.md"
    external.write_text("External synthetic contract must never be loaded")
    original_load = behavior_contract.load

    def isolated_load(root, **kwargs):
        import os
        assert os.environ.get("FLOWMORY_GLOBAL_PATH") != str(external)
        return original_load(root, **kwargs)

    monkeypatch.setattr(behavior_contract, "load", isolated_load)
    monkeypatch.setattr(key_store, "_SESSION_KEYS", {})
    monkeypatch.setenv("FLOWMORY_GLOBAL_PATH", str(external))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    script = runpy.run_path(str(SCRIPT))
    assert script["main"]() == 0
