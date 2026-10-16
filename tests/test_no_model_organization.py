"""The organization product cannot dispatch models, even through legacy opt-ins."""
import json
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import flowmory.memory_compiler as compiler
from flowmory import runner
from flowmory.events import make_event
from flowmory.inbox import submit_event
from flowmory.memory_federation import load_published_memory
from flowmory.providers import env_api


@pytest.fixture
def model_boundaries(monkeypatch):
    http = Mock(side_effect=RuntimeError("model HTTP must never run"))
    cli = Mock(side_effect=RuntimeError("model CLI must never run"))
    urllib = Mock(side_effect=RuntimeError("provider HTTP must never run"))
    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(post=http, HTTPError=RuntimeError))
    monkeypatch.setattr(compiler.subprocess, "run", cli)
    monkeypatch.setattr(env_api, "urlopen", urllib)
    return http, cli, urllib


def _enabled_config(provider="openai_compatible"):
    return replace(compiler.AnalysisConfig.from_env({}), enabled=True,
                   base_url="http://localhost:11434/v1", model="test-model",
                   provider=provider, command="/synthetic/bin/codex")


@pytest.mark.parametrize("source", ["environment", "file", "direct"])
def test_legacy_opt_in_cannot_enable_analysis(tmp_path, source, model_boundaries):
    if source == "environment":
        config = compiler.AnalysisConfig.from_env({"FLOWMORY_ANALYSIS_ENABLED": "1",
            "FLOWMORY_ANALYSIS_BASE_URL": "http://localhost:11434/v1",
            "FLOWMORY_ANALYSIS_MODEL": "test-model"})
    elif source == "file":
        path = tmp_path / compiler.CONFIG_PATH
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"enabled": True, "base_url": "http://localhost:11434/v1",
                                    "model": "test-model"}))
        config = compiler.load_analysis_config(tmp_path, env={})
    else:
        config = _enabled_config()
    assert config.is_usable() == (False, "disabled_by_policy")
    result = compiler.analyze_pending(tmp_path, config=config)
    assert result["status"] == "disabled_by_policy"
    assert result["analyzed"] == []
    assert all(boundary.call_count == 0 for boundary in model_boundaries)


@pytest.mark.parametrize("provider", ["openai_compatible", "codex_cli"])
def test_direct_provider_dispatch_is_disabled(tmp_path, provider, model_boundaries):
    config = _enabled_config(provider)
    result = compiler.classify_with_provider(config, prompt="Classify local records",
                                              evidence=[], cache_root=tmp_path)
    assert result == (None, "disabled_by_policy")
    if provider == "codex_cli":
        assert compiler.classify_with_codex_cli(config, prompt="Classify local records",
                                                cache_root=tmp_path) == (None, "disabled_by_policy")
    assert all(boundary.call_count == 0 for boundary in model_boundaries)


def test_direct_env_api_provider_cannot_send_http(model_boundaries):
    provider = env_api.EnvApiProvider(env={"FLOWMORY_API_ENDPOINT": "http://localhost:11434/v1"})
    with pytest.raises(RuntimeError, match="disabled_by_policy"):
        provider.complete("Classify local records")
    with pytest.raises(RuntimeError, match="disabled_by_policy"):
        provider.classify("a local decision", ["decision", "workflow"])
    assert all(boundary.call_count == 0 for boundary in model_boundaries)


def test_disabled_analysis_preserves_historical_bytes(tmp_path, model_boundaries):
    path = tmp_path / compiler.ANALYSIS_DIR / "historical.json"
    path.parent.mkdir(parents=True)
    original = b'{"candidate_id":"historical","state":"accepted","claim":"Original text"}\n'
    path.write_bytes(original)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = compiler.analyze_pending(tmp_path, config=_enabled_config())
    after = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert result["status"] == "disabled_by_policy"
    assert after == before
    assert all(boundary.call_count == 0 for boundary in model_boundaries)


@pytest.mark.parametrize("legacy_enabled", [False, True])
def test_rule_cycle_publishes_useful_memory_without_analysis_queue(
    tmp_path, monkeypatch, model_boundaries, legacy_enabled
):
    # Isolate native collection and codegraph: exercise real rule ingestion,
    # project pages, candidates, federation, and exports on synthetic data.
    from flowmory import cbmem_source, watch
    monkeypatch.setattr(runner, "_adapter_modules_for", lambda root: ())
    monkeypatch.setattr(runner, "_observer_modules_for", lambda root: ())
    monkeypatch.setattr(runner, "_sweep_shell_events", lambda root: 0)
    monkeypatch.setattr(runner, "sync_registered_projects", lambda root: {"status": "healthy", "projects": {}})
    monkeypatch.setattr(watch, "configured_source_groups", lambda root: ())
    monkeypatch.setattr(watch, "harvest_sources", lambda root: None)
    monkeypatch.setattr(cbmem_source, "harvest_cbmem", lambda root: [])
    seed = Mock(side_effect=AssertionError("analysis queue must not be seeded"))
    analyze = Mock(side_effect=AssertionError("analysis scheduler must not run"))
    monkeypatch.setattr(runner, "seed_analysis_candidates", seed, raising=False)
    monkeypatch.setattr(runner, "analyze_pending", analyze, raising=False)
    monkeypatch.setenv("FLOWMORY_ANALYSIS_ENABLED", "1" if legacy_enabled else "0")
    project = tmp_path / "synthetic-project"
    project.mkdir()
    submit_event(tmp_path, make_event(tool="codex", project_path=str(project), project_id="quality-project",
        event_type="decision", task="Maintain local encrypted backup", decisions=[
            "Preserve original local records and source references when organizing backup history."],
        source={"kind": "synthetic", "path": "fixture/decision"}))
    snapshot = tmp_path / "raw/tool-snapshots/codex/current/memory.md"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("- Backup policy: preserve encrypted local backups and original source references.\n")
    report = runner._run_cycle_stages(tmp_path)
    assert report.counts["processed"] == 1
    published = load_published_memory(tmp_path)
    assert any("preserve encrypted local backups" in row["statement"] for row in published["claims"])
    assert seed.call_count == analyze.call_count == 0
    assert not (tmp_path / compiler.ANALYSIS_DIR).exists()
    assert report.analysis_report["status"] == "disabled_by_policy"
    assert all(boundary.call_count == 0 for boundary in model_boundaries)
