"""Test the no-op LLM provider."""

from __future__ import annotations

import pytest

from flowmory.providers import get_provider
from flowmory.providers.noop import NoopProvider


def test_default_provider_is_noop() -> None:
    provider = get_provider()
    assert isinstance(provider, NoopProvider)
    assert provider.is_noop()


def test_noop_complete_is_empty() -> None:
    provider = NoopProvider()
    result = provider.complete("anything", max_tokens=64)
    assert result.text == ""
    assert result.confidence == 0.0


def test_noop_classify_is_empty() -> None:
    provider = NoopProvider()
    label, confidence = provider.classify("text", labels=["a", "b"])
    assert label == ""
    assert confidence == 0.0


def test_unknown_provider_raises() -> None:
    import pytest

    with pytest.raises(ValueError):
        get_provider("nope-not-a-provider")


def test_env_api_provider_requires_env(monkeypatch) -> None:
    from flowmory.providers.env_api import EnvApiProvider

    monkeypatch.delenv("FLOWMORY_API_KEY", raising=False)
    monkeypatch.delenv("FLOWMORY_API_ENDPOINT", raising=False)
    import pytest

    with pytest.raises(RuntimeError):
        EnvApiProvider()






def test_env_api_provider_rejects_remote_without_key() -> None:
    from flowmory.providers.env_api import EnvApiProvider
    import pytest

    with pytest.raises(RuntimeError, match="non-local endpoint"):
        EnvApiProvider(env={"FLOWMORY_API_ENDPOINT": "https://example.test/v1"})

@pytest.mark.parametrize("operation", ["complete", "classify"])
@pytest.mark.parametrize("settings", [
    {"FLOWMORY_API_ENDPOINT": "http://localhost:11434/v1"},
    {"FLOWMORY_API_ENDPOINT": "https://model.example.test/v1", "FLOWMORY_API_KEY": "synthetic-private-key"},
    {"FLOWMORY_API_ENDPOINT": "http://127.0.0.1:9000/v1", "FLOWMORY_API_MAX_RESPONSE_BYTES": "8"},
])
def test_env_api_refuses_before_http_for_every_legacy_configuration(monkeypatch, operation, settings):
    from flowmory.providers import env_api
    calls = []
    monkeypatch.setattr(env_api, "urlopen", lambda *a, **k: calls.append(k))
    provider = env_api.EnvApiProvider(env=settings)
    with pytest.raises(RuntimeError, match="disabled_by_policy"):
        if operation == "complete":
            provider.complete("use only local evidence", max_tokens=9000)
        else:
            provider.classify("local evidence", ["workflow", "relationship"])
    assert calls == []
