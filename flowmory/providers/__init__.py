"""Historical provider interfaces retained for data/API compatibility.

Organization is model-free. The default provider is a no-op and the legacy API
provider refuses requests; provider configuration cannot opt into analysis.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class CompletionResult:
    text: str
    confidence: float = 0.0


class LLMProvider(Protocol):
    """Minimal interface the ingest pipeline depends on."""

    name: str

    def complete(self, prompt: str, *, max_tokens: int = 512) -> CompletionResult: ...

    def classify(self, text: str, labels: list[str]) -> tuple[str, float]: ...

    def is_noop(self) -> bool: ...


def get_provider(name: str | None = None) -> LLMProvider:
    """Resolve a provider by short name. Defaults to ``noop``."""

    chosen = (name or "").strip().lower() or "noop"
    if chosen == "noop":
        from flowmory.providers.noop import NoopProvider

        return NoopProvider()
    if chosen in {"env", "api"}:
        from flowmory.providers.env_api import EnvApiProvider

        return EnvApiProvider()
    raise ValueError(f"unknown LLM provider: {name!r}")


def register_provider(name: str, factory: Any) -> None:
    """Register an in-process provider factory. Use for tests."""

    # Local registry avoids pulling in extra deps just to register.
    from flowmory.providers import registry as _registry

    _registry._REGISTRY[name.strip().lower()] = factory  # type: ignore[attr-defined]


__all__ = ["CompletionResult", "LLMProvider", "get_provider", "register_provider"]
