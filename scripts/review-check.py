#!/usr/bin/env python3
"""Independently check synthetic review and encrypted restoration over real HTTP.

No wallet extension, AI account, remote storage or native session is used.
All data and keys are disposable; no credentials are printed or retained.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flowmory import gateway, key_store, webauth
from flowmory.review_example import seed_review_example


def require(condition: bool, label: str) -> None:
    if not condition:
        raise RuntimeError(label)


@contextmanager
def server(root: Path):
    service = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(root))
    worker = threading.Thread(target=service.serve_forever, daemon=True)
    worker.start()
    try:
        yield service.server_port
    finally:
        service.shutdown()
        service.server_close()
        worker.join()


def request(port: int, method: str, path: str, body=None, token="", expected=200):
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        connection.request(method, path, body=json.dumps(body) if body is not None else None,
                           headers=headers)
        response = connection.getresponse()
        payload = json.loads(response.read())
        require(response.status == expected, f"Unexpected HTTP status for {method} {path}")
        require(payload.get("ok") is (expected == 200), f"Unexpected response for {path}")
        return payload["data"] if expected == 200 else payload["error"]
    finally:
        connection.close()


def login(port: int, private_key) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    number, address = int.from_bytes(raw, "big"), ""
    while number:
        number, digit = divmod(number, 58)
        address = webauth._BASE58[digit] + address
    address = "1" * (len(raw) - len(raw.lstrip(b"\0"))) + address
    nonce = request(port, "POST", "/api/auth/wallet/nonce", {"address": address})["nonce"]
    session = request(port, "POST", "/api/auth/wallet/verify", {
        "address": address, "nonce": nonce, "signature": private_key.sign(nonce.encode()).hex(),
    })
    return session["token"]


def run_check(base_dir: Path) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    # Context must resolve only each temporary runtime's own contract.
    os.environ.pop("FLOWMORY_GLOBAL_PATH", None)
    with tempfile.TemporaryDirectory(prefix="flowmory-review-check-", dir=base_dir) as directory:
        run = Path(directory)
        source, target, project = run / "source", run / "target", run / "sample_project"
        for folder in (source / "state", target, project):
            folder.mkdir(parents=True)
        (source / "state/demo-config.json").write_text(json.dumps({
            "demo": True, "instance_id": run.name, "project_path": str(project),
            "allowed_binding_roots": [str(project)],
        }))
        seed_review_example(source)
        key = Ed25519PrivateKey.generate()
        with server(source) as first, server(target) as second:
            collected = request(first, "POST", "/api/workflow/collect", {})
            rows = request(first, "GET", "/api/workflow/candidates")["items"]
            require(len(collected["processed"]) == 3 and len(rows) == 1, "Synthetic collection")
            candidate_id = rows[0]["id"]
            request(first, "POST", f"/api/workflow/candidates/{candidate_id}/review", {"decision": "accept"})
            publication = request(first, "POST", "/api/unified/publish", {})
            preview = request(first, "POST", "/api/workflow/context-preview", {"tool_id": "claude-code"})
            require(preview["host_read_verified"] is False
                    and preview["release_id"] == publication["release_id"]
                    and any(row.get("candidate_id") == candidate_id for row in preview["claims"]),
                    "Synthetic context preview")
            print("PASS: Synthetic review -> publication -> Claude context preview (not native proof)", flush=True)
            token = login(first, key)
            restored_token = login(second, key)
            print("PASS: Signed HTTP session in two isolated runtimes", flush=True)
            vault = request(first, "POST", "/api/vault/setup", {}, token)
            unlocked = request(first, "POST", "/api/vault/unlock", {
                "vault_id": vault["vault_id"], "recovery_code": vault["recovery_code"],
            }, token)
            (source / "wiki").mkdir(exist_ok=True)
            marker = source / "wiki/reviewer-example.md"
            marker.write_text("Synthetic remembered calculator context; no native host evidence.\n")
            saved = request(first, "POST", "/api/backup/create", {
                "mode": "local", "vault_id": vault["vault_id"], "key_handle": unlocked["key_handle"],
            }, token)
            envelope = request(first, "GET", f"/api/backup/download?backup_id={saved['backup_id']}", token=token)
            package = base64.b64decode(envelope["encrypted_payload_b64"], validate=True)
            require(saved["status"] == "complete" and package.startswith(b"LWM3")
                    and envelope["sha256"] == hashlib.sha256(package).hexdigest()
                    and envelope["byte_size"] == len(package) > 0, "Format 3 receipt and checksum")
            print("PASS: Format 3 export with a saved receipt and matching checksum", flush=True)
            restore_body = {"backup_id": saved["backup_id"], "encrypted_payload_b64": envelope["encrypted_payload_b64"],
                            "recovery_code": vault["recovery_code"]}
            error = request(second, "POST", "/api/restore/prepare", {
                **restore_body, "recovery_code": key_store.encode_recovery_code(secrets.token_bytes(32)),
            }, restored_token, expected=400)
            require("Key unwrap failed" in error["message"], "Wrong root key rejection")
            print("PASS: Wrong recovery code rejected by decryption", flush=True)
            corrupted = package[:-1] + bytes([package[-1] ^ 1])
            error = request(second, "POST", "/api/restore/prepare", {
                **restore_body, "encrypted_payload_b64": base64.b64encode(corrupted).decode("ascii"),
            }, restored_token, expected=400)
            require("Payload decryption failed" in error["message"], "Tampered ciphertext rejection")
            print("PASS: Tampered package rejected by authenticated decryption", flush=True)
            prepared = request(second, "POST", "/api/restore/prepare", restore_body, restored_token)
            require(prepared["status"] == "staged" and not (target / "wiki/reviewer-example.md").exists(),
                    "Preparation must not activate content")
            error = request(second, "POST", "/api/restore/activate", {
                "restore_job_id": prepared["restore_job_id"],
            }, restored_token, expected=400)
            require("approval" in error["message"] and not (target / "wiki/reviewer-example.md").exists(),
                    "Approval requirement")
            print("PASS: Activation without approval rejected; destination remains unchanged", flush=True)
            activated = request(second, "POST", "/api/restore/activate", {
                "restore_job_id": prepared["restore_job_id"], "approved": True,
            }, restored_token)
            require(activated["status"] == "awaiting_host_readback", "Native readback must remain pending")
            portable_files = {relative: value for relative, value in saved["manifest"]["file_hashes"].items()
                              if relative != "state/demo-config.json"
                              and not relative.startswith("state/vaults/")}
            for relative, expected_hash in portable_files.items():
                require(hashlib.sha256((target / relative).read_bytes()).hexdigest() == expected_hash,
                        "Restored file checksum mismatch")
            require((target / "wiki/reviewer-example.md").read_bytes() == marker.read_bytes(), "Restored marker mismatch")
            print(f"PASS: Restored content hash matches all {len(portable_files)} portable snapshot files; target configuration and vault storage stay local", flush=True)
            print("Native host readback remains unverified. No remote upload or blockchain transaction was performed.")
            request(first, "POST", "/api/vault/lock", {"key_handle": unlocked["key_handle"]}, token)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-dir", type=Path, default=Path("/private/tmp"))
    args = parser.parse_args()
    base = args.base_dir.resolve()
    if not base.is_relative_to(Path("/private/tmp")) or not base.is_dir():
        parser.error("Review checks require an existing directory under /private/tmp")
    print("Flowmory reviewer self-check: synthetic keys/storage, real local HTTP and cryptography")
    # This verifier replaces only OS credential storage. Production always uses
    # native Keychain; encrypted payloads, sessions and restore logic remain real.
    class SyntheticKeychain:
        def __init__(self):
            self.values = {}
        def get_password(self, service, account):
            return self.values.get((service, account))
        def set_password(self, service, account, value):
            self.values[service, account] = value
    original = key_store._system_keyring
    backend = SyntheticKeychain()
    key_store._system_keyring = lambda: backend
    try:
        run_check(base)
    except Exception as exc:  # noqa: BLE001 - keep all secret-bearing exceptions out of CLI output
        # Never print response bodies, keys, recovery codes, sessions or tracebacks.
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print(f"FAIL: {detail}; no success is claimed", file=sys.stderr)
        return 1
    finally:
        key_store._system_keyring = original
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
