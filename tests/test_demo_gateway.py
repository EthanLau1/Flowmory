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


def test_demo_api_restored_binding_plan_carries_and_applies_identity(tmp_path):
    from flowmory.project_id import load_project_map, save_project_map

    root, project, _home = demo_root(tmp_path)
    restore_job_id = "rst_0123456789abcdef"
    source_project_id = "restored-project"
    save_project_map(root, {"/old/machine/project": source_project_id})
    receipt = root / ".restore-transactions" / restore_job_id / "activation.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({
        "schema_version": 1, "restore_job_id": restore_job_id,
        "status": "awaiting_host_readback", "approved": True,
        "data_root": str(root.resolve()), "backup_id": "backup-example",
        "activated_at": "2026-01-01T00:00:00+00:00", "manifest": {"file_hashes": {}},
    }))

    with pytest.raises(gateway.ApiError, match="Session required"):
        gateway.handle_api(root, 'POST', '/api/tools/plan', body={
            'tool_id': 'codex', 'project_path': str(project),
            'restore_job_id': restore_job_id, 'source_project_id': source_project_id,
        })
    session = gateway.handle_api(root, 'POST', '/api/auth/local', body={})
    auth = {'Authorization': f"Bearer {session['token']}"}
    from flowmory import restore_activation

    restore_activation.save_job(root, {
        '_root': str(root.resolve()), '_wallet': session['wallet'], '_session_kind': 'local',
        'restore_job_id': restore_job_id, 'job_id': restore_job_id,
        'backup_id': 'backup-example', 'staged_dir': str(root / '.restore-staging' / restore_job_id),
        'status': 'awaiting_host_readback', 'stage': 'awaiting_host_readback',
        'created_at': '2026-01-01T00:00:00+00:00',
    })
    sources = gateway.handle_api(
        root, 'GET', '/api/restore/projects',
        params={'restore_job_id': [restore_job_id]}, auth_header=auth['Authorization'],
    )
    assert sources['projects'] == [{
        'project_id': source_project_id, 'label': 'project',
    }]

    plan = gateway.handle_api(root, 'POST', '/api/tools/plan', body={
        'tool_id': 'codex', 'project_path': str(project),
        'restore_job_id': restore_job_id, 'source_project_id': source_project_id,
    }, auth_header=auth['Authorization'])
    assert plan['restore_job_id'] == restore_job_id
    assert plan['source_project_id'] == source_project_id
    assert plan['target_project_path'] == str(project.resolve())
    with pytest.raises(gateway.ApiError, match="Session required"):
        gateway.handle_api(root, 'POST', '/api/tools/apply', body={'plan_hash': plan['plan_hash']})
    resumed_session = gateway.handle_api(root, 'POST', '/api/auth/local', body={})
    result = gateway.handle_api(
        root, 'POST', '/api/tools/apply', body={'plan_hash': plan['plan_hash']},
        auth_header=f"Bearer {resumed_session['token']}",
    )

    assert result['restore_job_id'] == restore_job_id
    assert result['source_project_id'] == source_project_id
    assert load_project_map(root)[str(project.resolve())] == source_project_id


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
