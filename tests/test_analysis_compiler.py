"""Memory Compiler contract tests.

Spec: docs/superpowers/specs/
      2026-07-31-flowmory-unified-behavior-memory-interface.md
      -> Implementation Changes / 5. Memory Compiler
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

import flowmory.memory_compiler as compiler
from flowmory import lockfile
from flowmory.memory_compiler import (
    Candidate,
    AnalysisConfig,
    cache_key_for,
    classify_with_provider,
    load_candidate,
    record_transition,
    reconcile_daily_budget,
    save_candidate,
    seed_candidate,
    review_analysis_candidate,
    load_accepted_analysis_candidates,
    validate_candidate,
    sanitize_evidence,
    reserve_daily_budget,
    validate_provider_payload,
)


def _candidate(**overrides: object) -> Candidate:
    payload = {
        "candidate_id": "c-1",
        "kind": "workflow",
        "claim": "Reuse the same daily memory refresh loop across two projects",
        "scope": ("p1", "p2"),
        "evidence_ids": ("e1", "e2"),
        "counterevidence_ids": ("e3",),
        "context": "Both projects emit a daily review event.",
        "uncertainty": "low",
        "validity": "current",
    }
    payload.update(overrides)
    return Candidate.from_dict(payload)


def test_seed_candidate_does_not_reset_existing_analysis_state(tmp_path: Path) -> None:
    candidate = _candidate(state="accepted")
    save_candidate(tmp_path, candidate)

    replacement = _candidate(state="pending_analysis", claim="new wording")
    path = seed_candidate(tmp_path, replacement)

    assert load_candidate(tmp_path, candidate.candidate_id) == candidate
    assert path.is_file()


def test_analysis_review_and_recall_require_human_acceptance(tmp_path: Path) -> None:
    candidate = _candidate(state="analyzed")
    save_candidate(tmp_path, candidate)

    review_analysis_candidate(tmp_path, candidate.candidate_id, decision="accept")

    assert load_accepted_analysis_candidates(tmp_path)[0]["candidate_id"] == "c-1"


# Configuration


def test_disabled_config_is_not_usable() -> None:
    assert AnalysisConfig.from_env({}).is_usable() == (False, "disabled_by_policy")


def test_explicit_empty_config_does_not_read_process_environment(monkeypatch) -> None:
    monkeypatch.setenv("FLOWMORY_ANALYSIS_ENABLED", "1")
    monkeypatch.setenv("FLOWMORY_ANALYSIS_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("FLOWMORY_ANALYSIS_MODEL", "unexpected-process-model")

    config = AnalysisConfig.from_env({})

    assert config.enabled is False
    assert config.base_url == ""
    assert config.model == ""


@pytest.mark.parametrize("url,key", [("http://localhost:11434/v1", ""),
    ("https://remote.example/v1", ""), ("https://remote.example/v1", "synthetic-key")])
def test_legacy_endpoint_config_never_enables_model_dispatch(url, key):
    cfg = AnalysisConfig.from_env({"FLOWMORY_ANALYSIS_ENABLED": "1", "FLOWMORY_ANALYSIS_BASE_URL": url,
        "FLOWMORY_ANALYSIS_MODEL": "legacy-model", "FLOWMORY_ANALYSIS_API_KEY": key})
    assert cfg.is_usable() == (False, "disabled_by_policy")






# Validator


@pytest.mark.parametrize("kind", ["workflow", "relationship", "conflict", "summary"])
def test_valid_candidate_passes(kind: str) -> None:
    ok, reason = validate_candidate(
        _candidate(kind=kind, evidence_ids=("e1", "e2")),
        known_event_ids={"e1", "e2", "e3"},
    )
    assert ok, reason


def test_fabricated_evidence_is_rejected() -> None:
    ok, reason = validate_candidate(
        _candidate(evidence_ids=("e1", "ghost")),
        known_event_ids={"e1"},
    )
    assert not ok and "fabricated_evidence" in reason


def test_overlap_between_claim_and_counter_is_rejected() -> None:
    ok, reason = validate_candidate(
        _candidate(evidence_ids=("e1", "e2"), counterevidence_ids=("e1",)),
        known_event_ids={"e1", "e2"},
    )
    assert not ok and "id_both_claim_and_counter" in reason


@pytest.mark.parametrize(
    "claim",
    [
        "This causes latency in ingest",
        "It happens because of the shell hook",
        "Tool X never reports back",
    ],
)
def test_forbidden_patterns_reject_claims(claim: str) -> None:
    ok, reason = validate_candidate(_candidate(claim=claim), known_event_ids={"e1", "e2", "e3"})
    assert not ok and "forbidden_pattern" in reason


def test_empty_claim_rejected() -> None:
    ok, reason = validate_candidate(_candidate(claim="   "), known_event_ids={"e1", "e2"})
    assert not ok and reason == "empty_claim"


def test_unknown_kind_rejected() -> None:
    ok, _ = validate_candidate(_candidate(kind="opinion"), known_event_ids={"e1", "e2"})
    assert not ok


def test_provider_payload_rejects_unknown_fields_and_evidence_drift() -> None:
    candidate = _candidate()
    ok, reason = validate_provider_payload({"claim": "ok", "unexpected": True}, candidate=candidate)
    assert not ok and reason.startswith("unsupported_provider_fields")

    ok, reason = validate_provider_payload(
        {"claim": "ok", "evidence_ids": ["ghost"]}, candidate=candidate
    )
    assert not ok and reason == "provider_evidence_ids_drift"


def test_provider_payload_accepts_only_existing_evidence() -> None:
    candidate = _candidate()
    ok, reason = validate_provider_payload(
        {
            "kind": "workflow",
            "claim": "supported claim",
            "scope": ["p1", "p2"],
            "evidence_ids": ["e1", "e2"],
            "counterevidence_ids": ["e3"],
            "validity": "current",
        },
        candidate=candidate,
    )
    assert ok, reason


# Provider (no real network)


def test_policy_refuses_before_importing_optional_provider(monkeypatch, tmp_path):
    import builtins
    original_import = builtins.__import__
    imports = []
    def observe(name, *args, **kwargs):
        if name == "httpx":
            imports.append(name)
            raise ImportError("not installed")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", observe)
    assert classify_with_provider(AnalysisConfig.from_env({}), prompt="x", evidence=[], cache_root=tmp_path) == (None, "disabled_by_policy")
    assert imports == []


def test_provider_does_not_consume_or_rewrite_historical_cache(tmp_path):
    cfg = AnalysisConfig.from_env({"FLOWMORY_ANALYSIS_ENABLED": "1", "FLOWMORY_ANALYSIS_MODEL": "legacy"})
    evidence = [{"event_id": "e1", "task": "Original evidence"}]
    key = cache_key_for(cfg, prompt_hash=hashlib.sha256(b"x").hexdigest(), evidence_hash=compiler._hash_evidence(evidence))
    compiler._write_cached(tmp_path, key=key, payload={"claim": "Historical cached claim"})
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert classify_with_provider(cfg, prompt="x", evidence=evidence, cache_root=tmp_path) == (None, "disabled_by_policy")
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_provider_refusal_does_not_send_or_persist_api_key(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    calls = []
    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(post=lambda *a, **k: calls.append(k), HTTPError=OSError))
    cfg = AnalysisConfig.from_env({"FLOWMORY_ANALYSIS_ENABLED": "1", "FLOWMORY_ANALYSIS_API_KEY": "sk-" + "X" * 32})
    assert classify_with_provider(cfg, prompt="x", evidence=[], cache_root=tmp_path) == (None, "disabled_by_policy")
    assert calls == []
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    assert "sk-" not in repr(cfg)


def test_sanitize_evidence_keeps_contract_fields_and_redacts_secrets() -> None:
    sanitized = sanitize_evidence(
        [
            {
                "event_id": "e1",
                "tool": "codex",
                "project_id": "p1",
                "task": "Ship the change",
                "decisions": ["keep the source-backed path"],
                "raw_transcript": "do not send this",
                "api_key": "sk-" + "A" * 32,
            }
        ]
    )
    assert sanitized == [
        {
            "event_id": "e1",
            "tool": "codex",
            "project_id": "p1",
            "task": "Ship the change",
            "decisions": ["keep the source-backed path"],
        }
    ]


def test_daily_budget_is_persisted_and_rejects_over_budget(tmp_path: Path) -> None:
    assert reserve_daily_budget(tmp_path, token_count=8, budget=10) is True
    assert reserve_daily_budget(tmp_path, token_count=3, budget=10) is False
    payload = json.loads(
        (tmp_path / "state" / "analysis" / "usage.json").read_text(encoding="utf-8")
    )
    assert payload["used_tokens"] == 8


def test_daily_budget_reconciles_provider_usage(tmp_path: Path) -> None:
    assert reserve_daily_budget(tmp_path, token_count=20, budget=100) is True

    usage = json.loads((tmp_path / "state" / "analysis" / "usage.json").read_text(encoding="utf-8"))
    reconcile_daily_budget(tmp_path, reserved_tokens=20, actual_tokens=7)
    usage = json.loads((tmp_path / "state" / "analysis" / "usage.json").read_text(encoding="utf-8"))

    assert usage["used_tokens"] == 7
    assert usage["last_actual_tokens"] == 7


@pytest.mark.parametrize("state", ["pending_analysis", "retry_wait", "analyzed", "accepted"])
def test_legacy_retry_windows_cannot_resume_model_work(tmp_path, monkeypatch, state):
    save_candidate(tmp_path, _candidate(state=state))
    compiler._save_retry_state(tmp_path, "c-1", {"attempts": 2, "retry_at": "2026-08-01T00:00:30+00:00"})
    reserve_daily_budget(tmp_path, token_count=700, budget=1000)
    calls = []
    monkeypatch.setattr(compiler, "classify_with_provider", lambda *a, **k: calls.append(k))
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    for instant in ("2026-08-01T00:00:00+00:00", "2026-08-01T00:02:00+00:00"):
        report = compiler.analyze_pending(tmp_path, config=AnalysisConfig.from_env({"FLOWMORY_ANALYSIS_ENABLED": "1"}), now=datetime.fromisoformat(instant))
        assert report["status"] == "disabled_by_policy" and report["analyzed"] == []
    assert calls == []
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_policy_refusal_leaves_existing_cycle_owner_untouched(tmp_path, monkeypatch):
    held = lockfile.try_acquire_cycle(tmp_path)
    assert held.acquired
    monkeypatch.setattr(compiler, "_analyze_pending_unlocked", lambda *a, **k: pytest.fail("retired scheduler entered"))
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert compiler.analyze_pending(tmp_path)["status"] == "disabled_by_policy"
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert lockfile.release_cycle(tmp_path)


def test_disabled_compiler_does_not_change_pending_candidates(tmp_path: Path) -> None:
    candidate = _candidate(evidence_ids=("missing",), scope=("p1",))
    path = save_candidate(tmp_path, candidate)
    original = path.read_bytes()
    config = AnalysisConfig(
        enabled=False,
        base_url="",
        api_key="",
        model="",
        timeout_seconds=1,
        daily_token_budget=100_000,
        max_attempts=3,
    )

    report = compiler.analyze_pending(tmp_path, config=config)

    assert report == {
        "status": "disabled_by_policy",
        "analyzed": [],
        "deferred": [],
        "dead_letter": [],
        "errors": [],
    }
    assert path.read_bytes() == original
    assert not (tmp_path / "state" / "analysis" / "dead-letter").exists()


def test_policy_refuses_without_attempting_writer_lock(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(lockfile, "try_acquire_cycle", lambda *a, **k: calls.append(k))
    assert compiler.analyze_pending(tmp_path)["status"] == "disabled_by_policy"
    assert calls == []
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


# Persistence


def test_save_load_round_trip(tmp_path: Path) -> None:
    candidate = _candidate()
    save_candidate(tmp_path, candidate)
    restored = load_candidate(tmp_path, candidate.candidate_id)
    assert restored == candidate


def test_record_transition_appends_jsonl(tmp_path: Path) -> None:
    record_transition(
        tmp_path,
        "c-1",
        from_state="pending_analysis",
        to_state="analyzing",
        note="dispatched",
        evidence_hash="evidence-hash",
        actor="test",
    )
    record_transition(
        tmp_path,
        "c-1",
        from_state="analyzing",
        to_state="analyzed",
        note="response received",
    )
    target = tmp_path / "state" / "analysis" / "transitions" / "c-1.jsonl"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    payload = json.loads(lines[0])
    assert payload["from"] == "pending_analysis" and payload["to"] == "analyzing"
    assert payload["candidate_id"] == "c-1"
    assert payload["evidence_hash"] == "evidence-hash"
    assert payload["actor"] == "test"


def test_record_transition_rejects_invalid_state_change(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid candidate transition"):
        record_transition(
            tmp_path,
            "c-1",
            from_state="pending_analysis",
            to_state="promoted",
        )
