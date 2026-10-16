"""Isolated product binding checks: no real client profile or configuration writes."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from flowmory import local_tools


@pytest.fixture
def demo(tmp_path):
    root = tmp_path / 'data'
    project = tmp_path / 'project'
    home = tmp_path / 'profiles'
    for path in (root, project, home):
        path.mkdir()
    (root / 'state').mkdir()
    (root / 'state/demo-config.json').write_text(json.dumps({
        'project_path': str(project), 'home': str(home),
        'allowed_binding_roots': [str(project)],
    }))
    return root, project, home


def test_registration_is_identification_only(demo):
    root, project, home = demo
    row = local_tools.register(root, 'Codex', home=home)
    assert row['management_status'] == 'recognized_unverified'
    assert not (home / '.codex').exists()
    assert not (root / local_tools.RECEIPTS_DIR).exists()
    assert not (project / 'AGENTS.md').exists()
    assert len(local_tools._load(root)) == 1


def test_project_name_does_not_choose_adapter(demo):
    root, project, home = demo
    named = project / 'cursor'
    named.mkdir()
    info = local_tools.resolve_tool_input(root, str(named), home=home)
    assert info['matched_tools'] == []
    selected = local_tools.resolve_tool_input(root, str(named), tool_id='cursor', home=home)
    assert selected['matched_tools'] == ['cursor']


@pytest.mark.parametrize('variant', ['app', 'app_child', 'missing', 'file', 'escape', 'none'])
def test_unsafe_project_never_writes(demo, variant):
    root, project, home = demo
    app = project / 'Cursor.app'
    app.mkdir()
    child = app / 'Contents'
    child.mkdir()
    executable = project / 'cursor-bin'
    executable.write_text('sample binary')
    executable.chmod(0o700)
    outside = project.parent / 'outside'
    outside.mkdir()
    link = project / 'escape'
    link.symlink_to(outside, target_is_directory=True)
    targets = {'app': app, 'app_child': child, 'missing': project / 'missing',
               'file': executable, 'escape': link, 'none': None}
    before = executable.read_bytes()
    with pytest.raises(ValueError):
        local_tools.bind_tool(root, 'cursor', target_path=targets[variant], home=home)
    assert executable.read_bytes() == before
    assert not (app / '.cursorrules').exists()
    assert not (child / '.cursorrules').exists()
    assert not (outside / '.cursorrules').exists()
    assert not (home / '.cursor').exists()
    assert not (root / local_tools.RECEIPTS_DIR).exists()


def test_symlink_write_target_never_changes_external_file(demo):
    root, project, home = demo
    outside = project.parent / 'outside.txt'
    outside.write_text('human instructions')
    (project / 'AGENTS.md').symlink_to(outside)
    with pytest.raises(ValueError, match='escapes|symlink'):
        local_tools.plan_tool_binding(root, 'codex', project_path=project, home=home)
    assert outside.read_text() == 'human instructions'


@pytest.mark.parametrize('tool', ['unknown-agent', 'shell', 'vscode'])
def test_tool_without_real_project_adapter_rejected(demo, tool):
    root, project, home = demo
    with pytest.raises(ValueError):
        local_tools.bind_tool(root, tool, target_path=project, home=home)
    assert not (root / local_tools.RECEIPTS_DIR).exists()


@pytest.mark.parametrize('tool,relative', [
    ('codex', 'AGENTS.md'), ('claude-code', 'CLAUDE.md'),
    ('gemini-cli', 'GEMINI.md'), ('opencode', 'OPENCODE.md'),
    ('minimax', '.minimax/AGENTS.md'), ('trae', '.traerules'),
    ('antigravity', 'AGENTS.md'), ('cursor', '.cursorrules'),
])
def test_server_plan_preview_matches_actual_files(demo, tool, relative):
    root, project, home = demo
    path = project / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('Keep my own instructions\n')
    plan = local_tools.plan_tool_binding(root, tool, 'loc', project_path=project, home=home)
    assert path.read_text() == 'Keep my own instructions\n'
    receipt = local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)
    assert receipt['status'] == 'configured'
    assert receipt['verified'] is False
    assert receipt['written_files'] == plan['files_to_write']
    for change in plan['changes']:
        assert Path(change['path']).read_text() == change['after']
        assert 'Keep my own instructions' in path.read_text()
    with pytest.raises(ValueError, match='already applied'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)


def test_client_cannot_change_server_write_set(demo):
    root, project, home = demo
    plan = local_tools.plan_tool_binding(root, 'codex', project_path=project, home=home)
    forged = {**plan, 'files_to_write': [str(home / 'bad.md')]}
    with pytest.raises(ValueError, match='server plan'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], forged, home=home)
    assert not (home / 'bad.md').exists()
    assert not (project / 'AGENTS.md').exists()


def test_hash_is_not_a_client_authority(demo):
    root, project, home = demo
    with pytest.raises(ValueError, match='Plan hash'):
        local_tools.apply_tool_binding(root, '0' * 64, {'tool_id': 'codex'}, home=home)
    assert not (project / 'AGENTS.md').exists()


def test_conflicting_file_version_rejects_all_writes(demo):
    root, project, home = demo
    (project / 'AGENTS.md').write_text('before')
    plan = local_tools.plan_tool_binding(root, 'codex', project_path=project, home=home)
    (project / 'AGENTS.md').write_text('changed by a person')
    with pytest.raises(ValueError, match='changed after preview'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)
    assert (project / 'AGENTS.md').read_text() == 'changed by a person'
    assert not (root / local_tools.RECEIPTS_DIR).exists()


def test_expired_plan_rejected(demo):
    root, project, home = demo
    plan = local_tools.plan_tool_binding(root, 'codex', project_path=project, home=home)
    plan_file = root / local_tools.PLANS_DIR / (plan['plan_hash'] + '.json')
    saved = json.loads(plan_file.read_text())
    saved['expires_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    plan_file.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match='expired'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)
    assert not (project / 'AGENTS.md').exists()


def test_full_registration_capacity_rejects_before_writes(demo):
    root, project, home = demo
    (root / local_tools.MANUAL_FILE).write_text(json.dumps([{'id': str(n)} for n in range(128)]))
    with pytest.raises(ValueError, match='limit'):
        local_tools.register(root, 'Codex', home=home)
    with pytest.raises(ValueError, match='limit'):
        local_tools.bind_tool(root, 'codex', target_path=project, home=home)
    assert not (project / 'AGENTS.md').exists()
    assert not (home / '.codex').exists()


def test_capacity_rechecked_at_apply(demo):
    root, project, home = demo
    plan = local_tools.plan_tool_binding(root, 'codex', project_path=project, home=home)
    (root / local_tools.MANUAL_FILE).write_text(json.dumps([{'id': str(n)} for n in range(128)]))
    with pytest.raises(ValueError, match='limit'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)
    assert not (project / 'AGENTS.md').exists()


def test_failure_rolls_back_owned_writes(demo, monkeypatch):
    root, project, home = demo
    first = project / '.cursorrules'
    first.write_text('original human content')
    plan = local_tools.plan_tool_binding(root, 'cursor', project_path=project, home=home)
    original_write = Path.write_text
    def fail_second(path, text, *args, **kwargs):
        if path.name == 'flowmory.mdc':
            raise OSError('isolated injected write failure')
        return original_write(path, text, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', fail_second)
    with pytest.raises(ValueError, match='rolled back'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)
    assert first.read_text() == 'original human content'
    assert not (root / local_tools.RECEIPTS_DIR / 'cursor.json').exists()


def test_failure_does_not_rollback_concurrent_human_edit(demo, monkeypatch):
    root, project, home = demo
    first = project / '.cursorrules'
    first.write_text('original')
    plan = local_tools.plan_tool_binding(root, 'cursor', project_path=project, home=home)
    original_write = Path.write_text
    def fail_second(path, text, *args, **kwargs):
        if path.name == 'flowmory.mdc':
            original_write(first, 'concurrent human edit')
            raise OSError('isolated injected write failure')
        return original_write(path, text, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', fail_second)
    with pytest.raises(ValueError, match='residual files'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)
    assert first.read_text() == 'concurrent human edit'


def test_discovery_rechecks_file_without_overriding_native_coverage(demo, monkeypatch):
    root, project, home = demo
    local_tools.bind_tool(root, 'codex', target_path=project, home=home)
    monkeypatch.setattr(local_tools.hub_service, 'list_tools', lambda *args, **kwargs: [
        {'tool_id': 'codex', 'configured': False, 'coverage_status': 'pending_integration'},
    ])
    rows = local_tools.discover(root, home=home)['tools']
    assert rows[0]['configured'] is True
    assert rows[0]['coverage_status'] == 'pending_integration'
    (project / 'AGENTS.md').write_text('changed outside the binder')
    rows = local_tools.discover(root, home=home)['tools']
    assert rows[0]['configured'] is False
    assert rows[0]['coverage_status'] == 'pending_integration'
    (project / 'AGENTS.md').unlink()
    assert local_tools.discover(root, home=home)['tools'][0]['configured'] is False


def test_workflow_uses_path_id_map_and_exact_filter(demo):
    root, project, home = demo
    (root / 'state/project-map.json').write_text(json.dumps({str(project): 'project-a', '/example/b': 'project-b'}))
    inbox = root / 'raw/events/inbox'
    inbox.mkdir(parents=True)
    for identity in ('project-a', 'project-b'):
        (inbox / (identity + '.json')).write_text(json.dumps({
            'project_id': identity, 'tool': 'codex', 'task': 'task mentions project-a',
            'session_id': identity, 'risks': [identity + ' risk'],
        }))
    summary = local_tools.workflow_status(root)
    assert summary['current_project']['id'] == 'project-a'
    assert [row['project_id'] for row in summary['recent_results']] == ['project-a']
    other = local_tools.workflow_status(root, project_id='project-b')
    assert other['current_project']['path'] == '/example/b'
    assert [row['project_id'] for row in other['recent_results']] == ['project-b']
    missing = local_tools.workflow_status(root, project_id='does-not-exist')
    assert missing['recent_results'] == []
    assert missing['pending_risks'] == []


def test_second_file_changed_during_apply_is_preserved(demo, monkeypatch):
    root, project, home = demo
    first = project / '.cursorrules'
    second = project / '.cursor/rules/flowmory.mdc'
    first.write_text('first original')
    second.parent.mkdir(parents=True)
    second.write_text('second original')
    plan = local_tools.plan_tool_binding(root, 'cursor', project_path=project, home=home)
    original_write = Path.write_text
    def concurrent_edit(path, text, *args, **kwargs):
        result = original_write(path, text, *args, **kwargs)
        if path == first:
            original_write(second, 'concurrent second edit')
        return result
    monkeypatch.setattr(Path, 'write_text', concurrent_edit)
    with pytest.raises(ValueError, match='changed during binding'):
        local_tools.apply_tool_binding(root, plan['plan_hash'], home=home)
    assert first.read_text() == 'first original'
    assert second.read_text() == 'concurrent second edit'
    assert not (root / local_tools.RECEIPTS_DIR / 'cursor.json').exists()


def test_workflow_deduplicates_same_event_across_buckets(demo):
    root, project, home = demo
    (root / 'state/project-map.json').write_text(json.dumps({str(project): 'project-a'}))
    payload = {'event_id': 'one-event', 'project_id': 'project-a', 'task': 'sample task'}
    for bucket in ('inbox', 'processed'):
        folder = root / 'raw/events' / bucket
        folder.mkdir(parents=True)
        (folder / 'one-event.json').write_text(json.dumps(payload))
    assert len(local_tools.workflow_status(root)['recent_results']) == 1


@pytest.mark.parametrize('explicit,expected', [
    (None, 'unknown'), ('passed', 'passed'), ('failed', 'failed'),
    ('reported', 'reported'), ('unknown', 'unknown'), ('success', 'unknown'),
    ({'status': 'passed'}, 'unknown'),
])
def test_workflow_exposes_only_explicit_bounded_verification_status(demo, explicit, expected):
    root, project, home = demo
    (root / 'state/project-map.json').write_text(json.dumps({str(project): 'sample-project'}))
    folder = root / 'raw/events/inbox'
    folder.mkdir(parents=True)
    payload = {
        'event_id': 'sample-event', 'project_id': 'sample-project',
        'project_path': str(project), 'task_id': 'sample-task', 'session_id': 'sample-session',
        'task': 'synthetic result', 'verification': ['tests passed'],
        'source': {
            'kind': 'native-hook', 'prompt': 'private request', 'transcript': ['private chat'],
            'verification': {'status': 'passed'},
            'host_proof': {'integration': 'codex-hook', 'event': 'Stop',
                           'session_id': 'sample-session', 'private': 'private content'},
        },
    }
    if explicit is not None:
        payload['verification_status'] = explicit
    event_file = folder / 'sample-event.json'
    event_file.write_text(json.dumps(payload))
    row = local_tools.workflow_status(root)['recent_results'][0]
    assert row['verification_status'] == expected
    assert row['project_id'] == 'sample-project'
    assert row['session_id'] == 'sample-session'
    assert row['task_id'] == 'sample-task'
    assert row['evidence_path'] == 'raw/events/inbox/sample-event.json'
    assert row['source']['kind'] == 'native-hook'
    assert 'prompt' not in row['source']
    assert 'transcript' not in row['source']
    assert 'verification' not in row['source']
    assert 'private' not in row['source']['host_proof']


def _demo_callback(demo, tool, *, direction='read', session='sample-session'):
    """Synthetic native-shaped adapter input, used only for normalization tests."""
    from flowmory import lifecycle
    root, project, home = demo
    config_path = root / 'state/demo-config.json'
    config = json.loads(config_path.read_text())
    config['demo'] = True
    config_path.write_text(json.dumps(config))
    integration = 'claude-code-hook' if tool == 'claude-code' else 'codex-hook'
    phase = 'SessionStart' if direction == 'read' else 'Stop'
    arguments = dict(tool=tool, project_path=project, session_id=session, source='native-hook',
                     host_proof={'integration': integration, 'event': phase, 'session_id': session})
    return lifecycle.start(root, **arguments) if direction == 'read' else lifecycle.stop(root, **arguments)


def test_demo_prepared_callback_is_not_semantic_readback(demo, monkeypatch):
    root, project, home = demo
    _demo_callback(demo, 'codex')
    _demo_callback(demo, 'codex', direction='write')
    monkeypatch.setattr(local_tools.hub_service, 'list_tools', lambda *args, **kwargs: [
        {'tool_id': 'codex', 'configured': True, 'coverage_status': 'supported',
         'delivery_status': 'verified_bidirectional', 'capture_status': 'ok'},
    ])
    (root / 'state/demo-native-status.json').write_text(json.dumps({
        'codex': {'session_id': 'sample-session', 'task_completed': False, 'test_exit_code': None},
    }))
    row = local_tools.discover(root, home=home)['tools'][0]
    assert row['delivery_status'] == 'prepared_for_host'
    assert row['coverage_status'] == 'verified_callbacks'
    assert row['capture_status'] == 'ok'
    assert row['readback_verified'] is False


@pytest.mark.parametrize('problem', ['none', 'missing_evidence', 'wrong_session', 'old_release', 'flag_only', 'outside_evidence'])
def test_demo_readback_requires_controller_evidence_for_current_session_release(demo, monkeypatch, problem):
    from flowmory.memory_federation import RELEASE_PATH
    root, project, home = demo
    _demo_callback(demo, 'claude-code')
    monkeypatch.setattr(local_tools.hub_service, 'list_tools', lambda *args, **kwargs: [
        {'tool_id': 'claude-code', 'configured': True, 'coverage_status': 'partially_supported',
         'delivery_status': 'verified_read'},
    ])
    (root / RELEASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / RELEASE_PATH).write_text(json.dumps({'release_id': 'current-release'}))
    evidence = root / 'state/demo-evidence/claude-use.json'
    evidence.parent.mkdir(parents=True)
    evidence.write_text(json.dumps({'session_id': 'sample-session', 'synthetic_test': True}))
    record = {'session_id': 'sample-session', 'release_id': 'current-release',
              'readback_verified': True, 'evidence_path': 'state/demo-evidence/claude-use.json'}
    if problem == 'missing_evidence':
        evidence.unlink()
    elif problem == 'wrong_session':
        record['session_id'] = 'other-session'
    elif problem == 'old_release':
        record['release_id'] = 'old-release'
    elif problem == 'flag_only':
        record = {'readback_verified': True}
    elif problem == 'outside_evidence':
        record['evidence_path'] = str(project / 'outside-evidence.json')
        (project / 'outside-evidence.json').write_text('{}')
    (root / 'state/demo-native-status.json').write_text(json.dumps({'claude_code': record}))
    row = local_tools.discover(root, home=home)['tools'][0]
    assert row['readback_verified'] is (problem == 'none')
    assert row['delivery_status'] == ('verified_readback' if problem == 'none' else 'prepared_for_host')
    assert row['coverage_status'] == 'verified_callbacks'


def test_generic_discovery_statuses_are_unchanged(demo, monkeypatch):
    root, project, home = demo
    monkeypatch.setattr(local_tools.hub_service, 'list_tools', lambda *args, **kwargs: [
        {'tool_id': 'codex', 'configured': True, 'coverage_status': 'supported',
         'delivery_status': 'verified_bidirectional'},
    ])
    row = local_tools.discover(root, home=home)['tools'][0]
    assert row['delivery_status'] == 'verified_bidirectional'
    assert row['coverage_status'] == 'supported'
    assert 'readback_verified' not in row


def test_demo_initial_project_id_exists_before_first_callback(demo):
    from flowmory.project_id import resolve_project_id
    root, project, home = demo
    assert not (root / 'state/project-map.json').exists()
    summary = local_tools.workflow_status(root)
    assert summary['current_project']['id'] == resolve_project_id(project).project_id
    assert summary['recent_results'] == []
    assert not (root / 'state/project-map.json').exists()


def test_demo_does_not_reuse_callbacks_from_another_project(demo, monkeypatch):
    root, project, home = demo
    config_file = root / 'state/demo-config.json'
    config = json.loads(config_file.read_text())
    config['demo'] = True
    config_file.write_text(json.dumps(config))
    monkeypatch.setattr(local_tools.hub_service, 'list_tools', lambda *args, **kwargs: [
        {'tool_id': 'codex', 'configured': False, 'coverage_status': 'supported',
         'delivery_status': 'verified_bidirectional'},
    ])
    row = local_tools.discover(root, home=home)['tools'][0]
    assert row['delivery_status'] == 'unverified'
    assert row['coverage_status'] == 'pending_integration'
    assert row['readback_verified'] is False
