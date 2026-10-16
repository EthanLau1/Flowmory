from flowmory import gateway, key_store

def test_two_phase_restore_and_readback_api_contract(tmp_path):
    """Synthetic protocol checks only; no real host readback is exercised."""
    root = tmp_path / "data_root"
    root.mkdir()

    # 1. Setup vault and create sample memory file
    vault = key_store.create_vault(root)
    wiki_dir = root / "wiki"
    wiki_dir.mkdir(parents=True, exist_ok=True)
    (wiki_dir / "sample_fact.md").write_text("# Sourced Memory\nKey finding: Format 3 active", encoding="utf-8")

    from flowmory import local_tools
    project = tmp_path / "sample-project"
    project.mkdir()
    home = tmp_path / "isolated-home"
    home.mkdir()
    plan = local_tools.plan_tool_binding(root, "cursor", project_path=project, home=home)
    local_tools.apply_tool_binding(root, plan["plan_hash"], home=home)

    # Authenticate wallet session
    from flowmory import webauth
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
    auth_header = "Bearer " + session["token"]

    # Unlock vault with session wallet
    unlocked = key_store.unlock_vault(root, vault["vault_id"], session_wallet=address)
    key_handle = unlocked["key_handle"]

    # Create Format 3 backup
    create_res = gateway._dispatch(
        root,
        "POST",
        "/api/backup/create",
        {},
        {"mode": "local", "vault_id": vault["vault_id"], "key_handle": key_handle},
        auth_header=auth_header,
    )
    backup_id = create_res["backup_id"]

    # 2. Modify memory file in current root to test staging isolation
    (wiki_dir / "sample_fact.md").write_text("# Dirty local state", encoding="utf-8")

    # Phase 1: Prepare restore
    prep_res = gateway._dispatch(
        root,
        "POST",
        "/api/restore/prepare",
        {},
        {"backup_id": backup_id, "key_handle": key_handle},
        auth_header=auth_header,
    )
    assert prep_res["status"] == "staged"
    assert "restore_job_id" in prep_res
    restore_job_id = prep_res["restore_job_id"]

    # Staging does NOT modify active root yet
    assert (wiki_dir / "sample_fact.md").read_text(encoding="utf-8") == "# Dirty local state"

    # Phase 2: Activate restore
    act_res = gateway._dispatch(
        root,
        "POST",
        "/api/restore/activate",
        {},
        {"restore_job_id": restore_job_id, "approved": True},
        auth_header=auth_header,
    )
    assert act_res["status"] == "awaiting_host_readback"

    # Active root is restored
    assert (wiki_dir / "sample_fact.md").read_text(encoding="utf-8") == "# Sourced Memory\nKey finding: Format 3 active"

    # A marker, receipt and arbitrary user-entered session are a report, not native proof.
    report_res = gateway._dispatch(
        root,
        "POST",
        "/api/restore/verify-readback",
        {},
        {
            "restore_job_id": restore_job_id,
            "tool_id": "cursor",
            "session_id": "sess_123",
            "marker": "Key finding: Format 3 active",
        },
        auth_header=auth_header,
    )
    assert report_res["status"] == "awaiting_host_readback"
    assert report_res["verified"] is False
    job = gateway._RESTORE_JOBS[restore_job_id]
    assert job["status"] == "awaiting_host_readback"
    assert "readback_proof" not in job
    assert job["readback_report"]["session_id"] == "sess_123"
    assert job["readback_report"]["marker"] == "Key finding: Format 3 active"
    assert "reported_at" in job["readback_report"]
