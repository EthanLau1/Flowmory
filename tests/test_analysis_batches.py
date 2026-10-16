"""Offline bounded map/reduce regressions; HTTP is replaced before dispatch."""

import json
from dataclasses import replace

import pytest

from flowmory import memory_compiler as compiler


def config(**overrides):
    return replace(
        compiler.AnalysisConfig(
            enabled=True, base_url="http://localhost/v1", api_key="", model="offline",
            timeout_seconds=1, daily_token_budget=20_000, max_attempts=1,
            request_token_budget=16_000,
        ),
        **overrides,
    )


def seed(root, count=160):
    events = [
        {
            "event_id": f"source-{i:04d}", "project_id": f"project-{i % 2}",
            "tool": "codex", "event_type": "decision", "task": "Check scoped refresh",
            "decisions": ["Inspect the refresh state"],
            "verification": ["PASS: scoped refresh", "FAIL: stale refresh persists"],
            "risks": ["Counterexample: stale refresh"],
        }
        for i in range(count)
    ]
    base = root / "raw/events/processed"
    base.mkdir(parents=True)
    for event in events:
        (base / f"{event['event_id']}.json").write_text(json.dumps(event))
    candidate = compiler.Candidate(
        candidate_id="large-parent", kind="workflow", claim="Scoped refresh observations",
        scope=("project-0", "project-1"),
        evidence_ids=tuple(event["event_id"] for event in events[:-1]),
        counterevidence_ids=(events[-1]["event_id"],),
    )
    compiler.save_candidate(root, candidate)
    return candidate, events




















def leaves(root, plan):
    return {cid: compiler.load_candidate(root, cid) for cid in plan
            if not compiler.load_candidate(root, cid).analysis_inputs}




@pytest.mark.parametrize("change", ["full_hash", "withdrawn", "counter_partition",
                                    "kind", "claim", "context"])
def test_leaf_reuse_requires_current_sources_and_matching_seed(tmp_path, change):
    original, events = seed(tmp_path)
    events[0]["decisions"] = ["unchanged prefix " * 100 + "old tail"]
    old_plan = compiler._analysis_batch_plan(tmp_path, original, events, config())
    old_leaves = leaves(tmp_path, old_plan)
    changed_id = events[0]["event_id"]
    affected = {cid for cid, leaf in old_leaves.items() if changed_id in leaf.evidence_ids}
    if change == "full_hash":
        events[0] = {**events[0], "decisions": ["unchanged prefix " * 100 + "new tail"]}
    elif change == "withdrawn":
        events[0] = {**events[0], "status": "withdrawn"}
    elif change == "counter_partition":
        original = replace(original, evidence_ids=original.evidence_ids[1:],
                           counterevidence_ids=(*original.counterevidence_ids, changed_id))
    else:
        original = replace(original, **{change: "relationship" if change == "kind"
                                      else "Changed semantic seed"})
    new_plan = compiler._analysis_batch_plan(tmp_path, original, events, config())
    assert affected.isdisjoint(leaves(tmp_path, new_plan))
    if change in {"kind", "claim", "context"}:
        assert set(old_leaves).isdisjoint(leaves(tmp_path, new_plan))






def reachable_candidates(root):
    candidates = {path.stem: compiler.load_candidate(root, path.stem)
                  for path in (root / compiler.ANALYSIS_DIR).glob("*.json")}
    todo = [cid for cid, item in candidates.items() if item.state != "retired" and (
        not item.analysis_parent_id or item.state not in {"pending_analysis", "retry_wait"}
    )]
    reachable = set()
    while todo:
        cid = todo.pop()
        if cid in reachable:
            continue
        reachable.add(cid)
        if cid in candidates:
            todo.extend(candidates[cid].analysis_inputs)
    return candidates, reachable


def test_replanning_retires_only_unreachable_unprocessed_reducers(tmp_path):
    original, events = seed(tmp_path)
    compiler._analysis_batch_plan(tmp_path, original, events, config())
    candidates, _ = reachable_candidates(tmp_path)
    old_reducers = [item for item in candidates.values() if item.analysis_inputs
                    and item.analysis_parent_id]
    assert len(old_reducers) >= 2
    protected = replace(old_reducers[0], state="analyzed")
    compiler.save_candidate(tmp_path, protected)
    human = replace(old_reducers[1], candidate_id="human-accepted", state="accepted")
    compiler.save_candidate(tmp_path, human)
    protected_snapshots = {item.candidate_id: (tmp_path / compiler.ANALYSIS_DIR /
                           f"{item.candidate_id}.json").read_bytes()
                           for item in [protected, human]}
    raw_snapshots = {path: path.read_bytes() for path in
                     (tmp_path / "raw/events/processed").glob("*.json")}
    receipt = tmp_path / "state/receipts/keep.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("keep receipt")
    current = compiler.load_candidate(tmp_path, original.candidate_id)
    for i in range(8):
        added = {**events[0], "event_id": f"000-added-{i}"}
        events = [added, *events]
        current = replace(current, evidence_ids=(added["event_id"], *current.evidence_ids))
        compiler._analysis_batch_plan(tmp_path, current, events, config())
        current = compiler.load_candidate(tmp_path, original.candidate_id)
        candidates, reachable = reachable_candidates(tmp_path)
        assert not [item for cid, item in candidates.items() if cid not in reachable
                    and item.analysis_inputs and item.analysis_parent_id
                    and item.state in {"pending_analysis", "retry_wait"}]
    assert all((tmp_path / compiler.ANALYSIS_DIR / f"{cid}.json").read_bytes() == snapshot
               for cid, snapshot in protected_snapshots.items())
    assert all(path.read_bytes() == snapshot for path, snapshot in raw_snapshots.items())
    assert receipt.read_text() == "keep receipt"
    transitions = [json.loads(line) for path in (tmp_path / compiler.TRANSITIONS_DIR).glob("*.jsonl")
                   for line in path.read_text().splitlines()]
    assert any(row["to"] == "retired" for row in transitions)
    last_transition = {row["candidate_id"]: row["to"] for row in transitions}
    for row in transitions:
        if row["to"] == "retired":
            path = tmp_path / compiler.ANALYSIS_DIR / f"{row['candidate_id']}.json"
            assert path.is_file()
            assert compiler.load_candidate(tmp_path, row["candidate_id"]).state == last_transition[
                row["candidate_id"]
            ]
    assert any(item.state == "retired" for item in candidates.values())


def test_retired_reducer_can_rejoin_identical_current_plan(tmp_path, monkeypatch):
    original, events = seed(tmp_path)
    old_plan = compiler._analysis_batch_plan(tmp_path, original, events, config())
    grown = original
    expanded = list(events)
    for i in range(2):
        added = {**events[0], "event_id": f"000-added-{i}"}
        grown = replace(grown, evidence_ids=(added["event_id"], *grown.evidence_ids))
        expanded.insert(0, added)
        compiler._analysis_batch_plan(tmp_path, grown, expanded, config())
    retired = {cid for cid in old_plan
               if (item := compiler.load_candidate(tmp_path, cid)) and item.state == "retired"}
    assert retired
    restored = compiler._analysis_batch_plan(tmp_path, original, events, config())
    assert retired <= set(restored)
    assert all(compiler.load_candidate(tmp_path, cid).state == "pending_analysis" for cid in retired)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert compiler.analyze_pending(tmp_path, config=config())["status"] == "disabled_by_policy"
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def ready_merge(root, *, long_child=False, huge_scope=False):
    parent, events = seed(root, count=2)
    scope = ("project-0", "project-1") if not huge_scope else tuple(
        f"project-{i:04d}" for i in range(1000)
    )
    children = []
    for i, event in enumerate(events):
        child = replace(
            parent, candidate_id=f"batch-ready-{i}", analysis_parent_id=parent.candidate_id,
            evidence_ids=(event["event_id"],) if i == 0 else (),
            counterevidence_ids=(event["event_id"],) if i == 1 else (), state="analyzed",
            claim="x" * 9000 if long_child else "Scoped observation",
            context="PASS and FAIL: scoped checks", uncertainty="Preserve failed checks",
            scope=scope, analysis_evidence_hash=compiler._hash_evidence(
                compiler.sanitize_evidence([event])
            ),
        )
        compiler.save_candidate(root, child)
        children.append(child)
    parent = replace(parent, analysis_inputs=tuple(child.candidate_id for child in children),
                     scope=scope)
    compiler.save_candidate(root, parent)
    return parent, events, children






def test_bounded_merge_is_explicit_semantic_coverage_not_verbatim(tmp_path):
    parent, events, children = ready_merge(tmp_path)
    proxy, prompt, rows, _ = compiler._analysis_merge_request(
        tmp_path, parent, {event["event_id"]: event for event in events}
    )
    payload = json.loads(prompt)
    assert payload["coverage"]["source_partition_complete"] is True
    assert payload["coverage"]["semantic_summary"] is True
    assert payload["coverage"]["verbatim_text"] is False
    assert sum(row["source_count"] for row in rows) == len(events)
    assert sum(row["counterevidence_count"] for row in rows) == 1
    assert set(proxy.evidence_ids) == {child.candidate_id for child in children}
    assert compiler.estimate_tokens(prompt) + 1200 < 16000




def test_partial_provider_result_does_not_limit_omitted_seed_fields(tmp_path):
    parent, _ = seed(tmp_path, count=2)
    parent = replace(parent, context="x" * 9000, uncertainty="y" * 9000)
    assert compiler.validate_provider_payload({"claim": "Valid claim"}, candidate=parent) == (
        True, ""
    )

@pytest.mark.parametrize("state", ["pending_analysis", "retry_wait", "analyzing", "analyzed", "accepted", "dead_letter", "retired"])
def test_large_legacy_batch_is_read_only_under_no_model_policy(tmp_path, monkeypatch, state):
    original, events = seed(tmp_path)
    compiler.save_candidate(tmp_path, replace(original, state=state))
    # Existing billing/cache/retry data is user history, not permission to resume.
    for rel, value in [(compiler.USAGE_PATH, {"used_tokens": 20_000}),
                       (compiler.CACHE_DIR / "old.json", {"claim": "Historical result"}),
                       (compiler.RETRY_DIR / "large-parent.json", {"attempts": 2})]:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
    calls = []
    monkeypatch.setattr(compiler, "classify_with_provider", lambda *a, **k: calls.append(k))
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    for budget in (1300, 5000, 16_000):
        report = compiler.analyze_pending(tmp_path, config=config(request_token_budget=budget))
        assert report["status"] == "disabled_by_policy" and report["analyzed"] == []
    assert calls == []
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert set(original.evidence_ids) | set(original.counterevidence_ids) == {e["event_id"] for e in events}


@pytest.mark.parametrize("gap", ["missing", "withdrawn", "operational"])
def test_inadmissible_batch_sources_are_never_dispatched_or_relabelled(tmp_path, monkeypatch, gap):
    original, _ = seed(tmp_path, count=2)
    path = tmp_path / "raw/events/processed" / f"{original.counterevidence_ids[0]}.json"
    if gap == "missing":
        path.unlink()
    else:
        value = json.loads(path.read_text())
        value.update({"status": "withdrawn"} if gap == "withdrawn" else {"event_type": "session_start"})
        path.write_text(json.dumps(value))
    calls = []
    monkeypatch.setattr(compiler, "classify_with_provider", lambda *a, **k: calls.append(k))
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert compiler.analyze_pending(tmp_path, config=config())["status"] == "disabled_by_policy"
    assert calls == []
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert compiler.load_candidate(tmp_path, original.candidate_id).state == "pending_analysis"


@pytest.mark.parametrize("field", ["claim", "context", "uncertainty"])
def test_historical_result_limits_are_utf8_bytes_and_never_truncate(tmp_path, field):
    parent, _ = seed(tmp_path, count=2)
    limit = compiler.RESULT_TEXT_BYTE_LIMITS[field]
    value = "\U0001f600" * (limit // 4)
    payload = {"claim": "Valid claim", field: value}
    original = json.dumps(payload)
    assert compiler.validate_provider_payload(payload, candidate=parent) == (True, "")
    assert json.dumps(payload) == original
    payload[field] += "x"
    assert compiler.validate_provider_payload(payload, candidate=parent) == (False, f"provider_{field}_limit_exceeded")
    assert payload[field] == value + "x"
