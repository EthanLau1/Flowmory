"""Shared pytest fixtures for cbmem tests."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest


@pytest.fixture
def stub_cbmem_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Drop a fake ``codebase-memory-mcp`` binary in tmp_path and point
    ``LBM_CBMEM_BIN`` at it. The fake is a +x empty file — tests mock
    ``subprocess.run`` so the binary is never actually executed; we only
    need it to be discoverable by ``cbmem.resolve_binary``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codebase-memory-mcp"
    fake.write_text("#!/bin/sh\necho stub\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("LBM_CBMEM_BIN", str(fake))
    return fake


@pytest.fixture(autouse=True)
def isolated_review_home_and_keyring(tmp_path_factory, monkeypatch):
    """Synthetic test home and keyring; honor each test's explicit home."""
    import os
    import sys
    original_home = os.environ.get("HOME")
    home = tmp_path_factory.mktemp("review-home")
    def test_home():
        value = os.environ.get("HOME")
        return Path(value) if value and value != original_home else home
    monkeypatch.setattr(Path, "home", test_home)
    monkeypatch.setitem(sys.modules, "keyring", None)
    # Tests never use the account's OS Keychain. The separate real acceptance
    # uses disposable entries; storage failure tests replace this boundary.
    from flowmory import key_store
    class TestKeychain:
        def __init__(self):
            self.values = {}
        def get_password(self, service, account):
            return self.values.get((service, account))
        def set_password(self, service, account, value):
            self.values[service, account] = value
    backend = TestKeychain()
    monkeypatch.setattr(key_store, "_system_keyring", lambda: backend)

@pytest.fixture
def source_runtime_python(tmp_path):
    """Run isolated subprocesses from current technical sources, never a stale install.

    The fixture is a disposable package runtime. It does not change installed
    host configuration or claim native-host acceptance.
    """
    import shutil
    import sys
    import sysconfig
    import venv

    runtime = tmp_path / "source-runtime"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(runtime)
    site = runtime / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[1]
    for package in ("flowmory", "adapters", "mcp"):
        shutil.copytree(source / package, site / package,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # Dependencies remain read-only; the copied current packages win resolution.
    (site / "dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
    return runtime / "bin/python"
