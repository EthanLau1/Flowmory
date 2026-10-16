"""Demo API tests are isolated; they do not exercise or alter native profiles."""
import json

import pytest

from flowmory import gateway


def demo_root(tmp_path):
    root = tmp_path / 'data'
    project = tmp_path / 'sample'
    home = tmp_path / 'profiles'
    (root / 'state').mkdir(parents=True)
    project.mkdir()
    home.mkdir()
    (root / 'state/demo-config.json').write_text(json.dumps({
        'demo': True, 'project_path': str(project), 'home': str(home),
        'instance_id': 'isolated-test', 'allowed_binding_roots': [str(project), str(home)],
    }))
    return root, project, home


def test_demo_api_identity_safe_plan_apply_and_readback(tmp_path):
    root, project, home = demo_root(tmp_path)
    identity = gateway.handle_api(root, 'GET', '/api/runtime/status')
    assert identity['demo'] is True
    assert identity['project']['path'] == str(project)
    resolved = gateway.handle_api(root, 'POST', '/api/tools/resolve', body={'input': str(project), 'tool_id': 'codex'})
    plan = gateway.handle_api(root, 'POST', '/api/tools/plan', body={
        'tool_id': 'codex', 'project_path': str(project), 'location_id': resolved['location_id'],
    })
    assert not (project / 'AGENTS.md').exists()
    receipt = gateway.handle_api(root, 'POST', '/api/tools/apply', body={'plan_hash': plan['plan_hash']})
    assert receipt['status'] == 'configured'
    assert (project / 'AGENTS.md').is_file()
    assert not (home / '.codex/AGENTS.md').exists()
    with pytest.raises(ValueError):
        gateway.handle_api(root, 'POST', '/api/tools/bind', body={'tool_id': 'codex'})


def test_demo_api_collect_publish_preview_are_separate(tmp_path):
    root, _, _ = demo_root(tmp_path)
    collected = gateway.handle_api(root, 'POST', '/api/workflow/collect', body={})
    assert collected['published'] is False
    assert gateway.handle_api(root, 'GET', '/api/workflow/candidates')['items'] == []
    gateway.handle_api(root, 'POST', '/api/unified/publish', body={})
    preview = gateway.handle_api(root, 'POST', '/api/workflow/context-preview', body={'tool_id': 'claude-code'})
    assert preview['status'] == 'prepared'
    assert preview['host_read_verified'] is False
    with pytest.raises(ValueError):
        gateway.handle_api(root, 'POST', '/api/workflow/candidates/invalid/review', body={'decision': 'correct'})


def test_demo_api_cannot_publish_personal_root(tmp_path):
    with pytest.raises(ValueError):
        gateway.handle_api(tmp_path, 'POST', '/api/unified/publish', body={})
