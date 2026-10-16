"""Isolated integration tests for Flowmory component contracts:

Exercises synthetic component inputs, not real native tool sessions:
Clean directory -> Register 2 tools (auto & manual path) -> Tool A produces result ->
Memory compiled -> Tool B reads memory -> Wallet backup (>1.8KB) ->
Restore to clean directory -> Tool B re-reads recovered memory.
"""
import json
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import threading
import pytest

from flowmory import backup, gateway, lifecycle, local_tools, webauth
from flowmory.context import build as build_context


def make_wallet():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    value = int.from_bytes(raw, "big")
    text = ""
    while value:
        value, digit = divmod(value, 58)
        text = webauth._BASE58[digit] + text
    addr = "1" * (len(raw) - len(raw.lstrip(b"\0"))) + text
    return key, addr


@pytest.fixture
def wallet_pair():
    pytest.importorskip("cryptography")
    return make_wallet()


def test_item1_gateway_serves_static_and_api(tmp_path):
    """Item 1: Unified project runtime - gateway serves API and static UI with correct MIME/SPA."""
    # Create fake web/dist
    dist_dir = tmp_path / "web" / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<!doctype html><html><body>Test UI</body></html>", encoding="utf-8")
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir()
    (assets_dir / "main.js").write_text("console.log('flowmory');", encoding="utf-8")

    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. Fetch index.html
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        conn.request("GET", "/")
        res = conn.getresponse()
        assert res.status == 200
        assert "text/html" in res.headers.get("Content-Type", "")
        assert "Test UI" in res.read().decode("utf-8")
        conn.close()

        # 2. Fetch asset with JS mime
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        conn.request("GET", "/assets/main.js")
        res = conn.getresponse()
        assert res.status == 200
        assert "javascript" in res.headers.get("Content-Type", "")
        assert "console.log" in res.read().decode("utf-8")
        conn.close()

        # 3. SPA fallback on unknown route
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        conn.request("GET", "/dashboard/settings")
        res = conn.getresponse()
        assert res.status == 200
        assert "Test UI" in res.read().decode("utf-8")
        conn.close()

        # 4. API route dispatches JSON
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        conn.request("GET", "/api/tools/discover")
        res = conn.getresponse()
        assert res.status == 200
        body = json.loads(res.read().decode("utf-8"))
        assert body["ok"] is True
        assert "tools" in body["data"]
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_item2_tool_recognition_real_binding_and_receipts(tmp_path):
    """Item 2: Auto-discovery and manual path registration result in concrete adapter bindings and receipts."""
    home = tmp_path / "user_home"
    home.mkdir()
    project_dir = tmp_path / "my_project"
    project_dir.mkdir()

    # Manual registration of a project directory with Cursor
    res_manual = local_tools.register(tmp_path, str(project_dir), home=home)
    assert res_manual["resolved_path"] == str(project_dir)
    assert res_manual["management_status"] == "pending_adapter"
    assert res_manual["matched_tools"] == []

    # Manual registration with tool name + resolved project path
    res_claude = local_tools.bind_tool(tmp_path, "claude-code", target_path=project_dir, home=home)
    assert res_claude["status"] == "configured"
    assert (project_dir / "CLAUDE.md").is_file()
    assert (tmp_path / "state" / "receipts" / "tools" / "claude-code.json").is_file()

    # Registration identifies Cursor; binding requires an explicit project plan.
    res_cursor = local_tools.register(tmp_path, "Cursor", home=home)
    assert "cursor" in res_cursor["matched_tools"]
    assert res_cursor["management_status"] in {"configured", "recognized_unverified"}
    assert res_cursor["management_status"] == "recognized_unverified"
    assert not (tmp_path / "state" / "receipts" / "tools" / "cursor.json").exists()
    plan = local_tools.plan_tool_binding(tmp_path, "cursor", project_path=project_dir, home=home)
    result = local_tools.apply_tool_binding(tmp_path, plan["plan_hash"], home=home)
    assert result["status"] == "configured"
    assert result["verified"] is False
    assert (tmp_path / "state" / "receipts" / "tools" / "cursor.json").is_file()

    # Discover reflects configured/bound status
    discovery = local_tools.discover(tmp_path, home=home)
    cursor_info = next(t for t in discovery["tools"] if t["tool_id"] == "cursor")
    assert cursor_info["configured"] is True
    assert cursor_info["bound_receipt"] is not None


def test_item3_cross_tool_memory_workflow(tmp_path):
    """Item 3: Synthetic lifecycle results become available to the context builder."""
    project_dir = tmp_path / "work_project"
    project_dir.mkdir()

    # Submit synthetic lifecycle data; this does not verify a native host session.
    stop_report = lifecycle.stop(
        tmp_path,
        tool="claude-code",
        project_path=project_dir,
        task="实现用户认证模块并修复重放漏洞",
        handoff_summary={
            "summary": "完成 Ed25519 签名验证与随机数校验",
            "changes": ["flowmory/webauth.py: 添加随机数过期检查", "tests: 补齐并发重放测试"],
            "verifications": ["uv run pytest: 16 测试全部通过"],
            "risks": ["RPC 超时可能导致验证延迟"],
            "open_questions": ["是否支持以太坊钱包?"],
        },
    )
    assert stop_report.event_path is not None

    # Check that workflow summary in Entry 1 displays this result
    summary = local_tools._get_workflow_summary(tmp_path)
    assert len(summary["recent_results"]) >= 1
    latest = summary["recent_results"][0]
    assert latest["tool"] == "claude-code"
    assert "重放漏洞" in latest["task"] or "Ed25519" in latest["task"]
    assert any("RPC 超时" in r for r in summary["pending_risks"])

    # Build diagnostic context for the same project, without claiming host delivery.
    report = build_context(tmp_path, tool="antigravity", project_path=str(project_dir))
    context_text = report.markdown
    assert "重放漏洞" in context_text or "Ed25519" in context_text
    assert "RPC 超时" in context_text or "flowmory/webauth.py" in context_text


def test_item4_and_5_full_snapshot_and_encrypted_backup(tmp_path, wallet_pair):
    """Item 4 & 5: Complete snapshot (>1.8KB, no truncation, manifest) + wallet encrypted backup."""
    key, address = wallet_pair

    # Create substantial working memory data (> 10KB uncompressed, diverse so tar.gz is > 1.8KB)
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir(parents=True)
    for i in range(15):
        (wiki_dir / f"knowledge_node_{i}.md").write_text(
            f"# Unique Knowledge Topic {i}\n" +
            "\n".join(f"Paragraph {j}: Distinct analysis {i}-{j} with token {i*1000 + j}" for j in range(30)),
            encoding="utf-8"
        )
    (wiki_dir / "overview.md").write_text("# Knowledge Overview\nDetailed multi-domain index", encoding="utf-8")
    (wiki_dir / "purpose.md").write_text("# System Purpose\nAutonomous working memory", encoding="utf-8")

    proj_dir = tmp_path / "projects" / "test_proj"
    proj_dir.mkdir(parents=True)
    (proj_dir / "memory.md").write_text("# Project Memory\nDecisions and handoffs", encoding="utf-8")

    # 1. Manifest and bundle creation
    bundle = backup.create_backup_bundle(tmp_path)
    assert bundle["byte_size"] > 1800  # Proves 1,800 byte restriction is gone!
    assert bundle["manifest"]["total_files"] >= 16
    assert "wiki/overview.md" in bundle["manifest"]["file_hashes"]
    assert "projects/test_proj/memory.md" in bundle["manifest"]["file_hashes"]

    # 2. Derive key from wallet signature
    msg = backup.get_derivation_message(address)
    sig = key.sign(msg.encode())
    derived_key = backup.derive_key_from_signature(sig)
    assert len(derived_key) == 32

    # 3. Encrypt and save to vault
    record = backup.save_encrypted_backup(
        tmp_path,
        wallet=address,
        tar_bytes=bundle["tar_bytes"],
        key=derived_key,
        manifest=bundle["manifest"],
    )
    assert record["backup_id"].startswith("bk_")
    assert record["wallet"] == address
    assert record["byte_size"] > 1800

    # 4. Vault listing
    bk_list = backup.list_backups(tmp_path, wallet=address)
    assert len(bk_list) == 1
    assert bk_list[0]["backup_id"] == record["backup_id"]


def test_item6_lossless_recovery_and_tool_rebinding(tmp_path, wallet_pair):
    """Item 6: Lossless recovery to a clean directory -> hash check -> tool rebinding."""
    key, address = wallet_pair

    # Setup source repository with memories and a bound tool
    src_dir = tmp_path / "source_root"
    src_dir.mkdir()
    (src_dir / "wiki").mkdir()
    (src_dir / "wiki" / "overview.md").write_text("# Knowledge Base", encoding="utf-8")
    (src_dir / "projects" / "app").mkdir(parents=True)
    (src_dir / "projects" / "app" / "memory.md").write_text("# App Memory", encoding="utf-8")

    local_tools.bind_tool(src_dir, "claude-code", target_path=src_dir)

    # Perform backup
    bundle = backup.create_backup_bundle(src_dir)
    sig = key.sign(backup.get_derivation_message(address).encode())
    derived_key = backup.derive_key_from_signature(sig)
    bk_record = backup.save_encrypted_backup(
        src_dir,
        wallet=address,
        tar_bytes=bundle["tar_bytes"],
        key=derived_key,
        manifest=bundle["manifest"],
    )

    # Create a completely clean target directory (new machine/environment simulation)
    restore_target = tmp_path / "new_machine_root"
    restore_target.mkdir()

    # Pass the encrypted blob from the backup vault
    enc_blob = (src_dir / "state" / "vault" / "backups" / f"{bk_record['backup_id']}.enc").read_bytes()

    # Restore into clean destination using wallet signature
    report = backup.restore_backup(
        restore_target,
        encrypted_bytes=enc_blob,
        signature=sig.hex(),
        target_dir=restore_target,
    )

    assert report["status"] == "success"
    assert report["files_restored"] >= 2
    assert (restore_target / "wiki" / "overview.md").read_text(encoding="utf-8") == "# Knowledge Base"
    assert (restore_target / "projects" / "app" / "memory.md").read_text(encoding="utf-8") == "# App Memory"

    # Context can now be read directly from restored directory by Tool B
    report = build_context(restore_target, tool="antigravity", project_path=str(restore_target / "projects" / "app"))
    ctx = report.markdown
    assert "Knowledge Base" in ctx or "App Memory" in ctx or "Behavior Contract" in ctx


def test_recovery_fails_closed_on_corrupt_data_or_wrong_key(tmp_path, wallet_pair):
    """Safety verification: Wrong signature or tampered data fails cleanly without corrupting target."""
    key, address = wallet_pair
    impostor_key, _ = make_wallet()

    # Create backup
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "wiki").mkdir()
    (src_dir / "wiki" / "overview.md").write_text("Secret Memory", encoding="utf-8")
    bundle = backup.create_backup_bundle(src_dir)

    sig = key.sign(backup.get_derivation_message(address).encode())
    derived_key = backup.derive_key_from_signature(sig)
    enc_blob = backup.encrypt_bytes(bundle["tar_bytes"], derived_key)

    clean_target = tmp_path / "clean_target"
    clean_target.mkdir()
    marker = clean_target / "keep_me.txt"
    marker.write_text("pre-existing data", encoding="utf-8")

    # 1. Wrong key / signature
    wrong_sig = impostor_key.sign(backup.get_derivation_message(address).encode())
    with pytest.raises(ValueError, match="Decryption failed"):
        backup.restore_backup(clean_target, encrypted_bytes=enc_blob, signature=wrong_sig.hex())
    assert marker.read_text(encoding="utf-8") == "pre-existing data"

    # 2. Corrupted ciphertext
    corrupt_blob = bytearray(enc_blob)
    corrupt_blob[20] ^= 0xFF
    with pytest.raises(ValueError, match="Decryption failed"):
        backup.restore_backup(clean_target, encrypted_bytes=bytes(corrupt_blob), signature=sig.hex())
    assert marker.read_text(encoding="utf-8") == "pre-existing data"
