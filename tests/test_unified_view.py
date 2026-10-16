import json
import shutil
from datetime import datetime, timedelta, timezone
from http import HTTPStatus

import pytest

from flowmory import gateway


def published_root(root):
    now = datetime.now(timezone.utc).isoformat()
    directory = root / "state/federation/releases"
    directory.mkdir(parents=True)
    release_id = "release-test-123"
    claims = [
        {"claim_id": "loop", "statement": "按 Loop 推进：确认状态 -> 查证 -> 执行 -> 验证。保留证据。", "status": "active", "scope": "global", "kind": "reference", "tool": "codex", "source_label": "agents", "line": 6, "captured_at": now},
        {"claim_id": "project", "statement": "示例项目使用标准库。", "status": "active", "scope": ["example"], "tool": "opencode", "captured_at": now},
        {"claim_id": "conflict", "statement": "存在相反意见。", "status": "conflicted", "scope": "global", "tool": "codex", "captured_at": now},
        {"claim_id": "old", "statement": "旧规则。", "status": "superseded", "scope": "global", "tool": "codex", "captured_at": now},
        {"claim_id": "expired", "statement": "过期观察。", "status": "active", "scope": "global", "tool": "codex", "captured_at": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()},
    ]
    (root / "state/federation/release.json").write_text(json.dumps({"release_id": release_id, "path": f"state/federation/releases/{release_id}.json"}))
    (directory / f"{release_id}.json").write_text(json.dumps({"release_id": release_id, "generated_at": now, "claims": claims}))
    for suffix in ["workflow", "conflicts"]:
        (directory / f"{release_id}-{suffix}.md").write_text("published")
    for tool in ["codex", "opencode", "claude-code"]:
        (root / "raw/tool-snapshots" / tool / "current").mkdir(parents=True)
    return claims


def test_unified_view_uses_published_rules_and_preserves_one_body(tmp_path):
    published_root(tmp_path)
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = gateway.handle_api(tmp_path, "GET", "/api/unified/status")
    assert result["available"] is True
    assert result["workflow"]["id"] == "workflow"
    assert result["memory"]["id"] == "memory"
    assert result["workflow"]["steps"] == ["确认状态", "查证", "执行", "验证"]
    assert result["workflow"]["loop_source"]["id"] == "loop"
    assert result["memory"]["total_count"] == 2
    assert result["memory"]["scope_counts"] == {"global": 1, "project": 1, "unknown": 0}
    assert result["memory"]["conflict_count"] == 1
    assert result["coverage"]["unmerged_sources"] == ["claude-code"]
    assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_missing_release_is_not_a_zero_memory_body(tmp_path):
    result = gateway.handle_api(tmp_path, "GET", "/api/unified/status")
    assert result["available"] is False
    assert result["memory"]["total_count"] is None
    assert result["workflow"]["steps"] == []


def test_published_event_only_sources_count_as_captured_without_native_snapshots(tmp_path):
    published_root(tmp_path)
    shutil.rmtree(tmp_path / "raw/tool-snapshots")
    result = gateway.handle_api(tmp_path, "GET", "/api/unified/status")
    assert result["coverage"]["published_sources"] == ["codex", "opencode"]
    assert result["coverage"]["captured_sources"] == ["codex", "opencode"]
    assert result["coverage"]["unmerged_sources"] == []


def test_damaged_release_fails_without_falling_back_to_raw_candidates(tmp_path):
    published_root(tmp_path)
    (tmp_path / "state/federation/release.json").write_text('{"release_id":"bad","path":"../../private.json"}')
    with pytest.raises(gateway.ApiError) as error:
        gateway.handle_api(tmp_path, "GET", "/api/unified/status")
    assert error.value.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert error.value.code == "E_UNIFIED_RELEASE"


def test_non_global_or_conflicting_loop_is_not_presented_as_user_workflow(tmp_path):
    published_root(tmp_path)
    release = tmp_path / "state/federation/releases/release-test-123.json"
    payload = json.loads(release.read_text())
    payload["claims"][0]["scope"] = ["example"]
    payload["claims"][2]["statement"] = "按 Loop 推进：直接执行 -> 发布。"
    release.write_text(json.dumps(payload))
    result = gateway.handle_api(tmp_path, "GET", "/api/unified/status")
    assert result["workflow"]["steps"] == []
    assert result["workflow"]["loop_source"] is None
