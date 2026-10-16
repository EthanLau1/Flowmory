"""Native context prioritizes task evidence without changing stored history."""
from __future__ import annotations

import hashlib
import json

import pytest

from flowmory import context
from flowmory.handoff import create_handoff
from flowmory.memory_federation import compile_federated_memory
from flowmory.project_id import record_project
from flowmory.project_memory import rebuild_project_pages


def _setup(root):
    project = root / 'project'
    project.mkdir()
    pid = record_project(root, project).project_id
    return project, pid


def _source(root, pid, event_id, timestamp, *, task_id='installation', **updates):
    event = {'event_id': event_id, 'event_type': 'project_status', 'tool': 'codex',
             'project_id': pid, 'session_id': 'native-session', 'task_id': task_id,
             'timestamp': timestamp, 'task': 'Install deterministic organizer',
             'decisions': ['Keep original data'], 'changes': ['Update installed package'],
             'verification': ['Observed output: 105 modules; mismatches 0'],
             'risks': ['Assistant report (unverified): two model-free cycles succeeded']}
    event.update(updates)
    path = root / 'raw/events/processed/synthetic' / f'{event_id}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(event))
    return path


def _handoff(root, pid, *, timestamp, task_id='old-task'):
    packet = create_handoff(root, project_id=pid, task_id=task_id, objective='Earlier task',
                            current_state='Reported earlier status', next_action='Earlier proposal',
                            source_tool='codex')
    for path in [root / 'state/handoffs' / f'{packet.handoff_id}.json',
                 root / 'state/handoffs' / f'active-{pid}.json']:
        payload = json.loads(path.read_text())
        payload['created_at'] = timestamp
        path.write_text(json.dumps(payload))
    return packet


def _hash_sources(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for parent in ['raw', 'state/handoffs'] for p in (root / parent).rglob('*') if p.is_file()}


def test_latest_task_record_priority_and_native_source_labels(tmp_path):
    project, pid = _setup(tmp_path)
    old = _source(tmp_path, pid, 'earlier', '2026-10-14T01:00:00Z', task_id='earlier', task='Earlier generic task')
    newest = _source(tmp_path, pid, 'installed', '2026-10-14T10:00:00+08:00',
                     verification=['Observed output: installed modules 105; mismatches 0; [truncated: full source available] actual_passed=false; gold_passed=false'])
    rebuild_project_pages(tmp_path)
    compile_federated_memory(tmp_path)
    before = _hash_sources(tmp_path)
    report = context.build(tmp_path, tool='claude-code', project_path=str(project), limit=1)
    claim = report.data['unified_memory']['claims'][0]
    assert claim['kind'] == 'workflow_record' and claim['task_id'] == 'installation'
    assert 'Recent Task Records' in report.markdown
    assert report.markdown.index('Install deterministic organizer') < report.markdown.index('## Behavior Contract')
    assert 'decisions: Keep original data' in report.markdown
    assert 'changes: Update installed package' in report.markdown
    assert 'Observed output' in report.markdown and 'Assistant report (unverified)' in report.markdown
    assert 'No source-backed step order' in report.markdown
    assert 'actual_passed/gold_passed are labels' in report.markdown
    assert '[truncated:' in report.markdown
    assert newest.relative_to(tmp_path).as_posix() in report.markdown
    assert '2026-10-14T10:00:00+08:00' in report.markdown
    assert 'installed' in report.markdown and old.exists()
    assert before == _hash_sources(tmp_path)


def test_old_handoff_is_history_when_new_durable_task_exists(tmp_path):
    project, pid = _setup(tmp_path)
    packet = _handoff(tmp_path, pid, timestamp='2026-08-16T21:45:37+08:00')
    _source(tmp_path, pid, 'installed', '2026-10-14T10:00:00+08:00')
    compile_federated_memory(tmp_path)
    before = _hash_sources(tmp_path)
    report = context.build(tmp_path, tool='codex', project_path=str(project))
    assert report.data['active_handoff'] is None
    assert report.data['historical_handoff']['handoff_id'] == packet.handoff_id
    assert 'Historical Handoff (possibly stale)' in report.markdown
    assert '## Active Handoff' not in report.markdown
    assert before == _hash_sources(tmp_path)


@pytest.mark.parametrize('event_time,expected_active', [('2026-10-14T01:59:00Z', True), ('2026-10-14T02:01:00Z', False)])
def test_handoff_attribution_compares_instants_not_timezone_text(tmp_path, event_time, expected_active):
    project, pid = _setup(tmp_path)
    _handoff(tmp_path, pid, timestamp='2026-10-14T10:00:00+08:00')
    _source(tmp_path, pid, 'work', event_time)
    compile_federated_memory(tmp_path)
    report = context.build(tmp_path, tool='codex', project_path=str(project))
    assert bool(report.data['active_handoff']) is expected_active


def test_lifecycle_noise_does_not_displace_fresh_handoff(tmp_path):
    project, pid = _setup(tmp_path)
    packet = _handoff(tmp_path, pid, timestamp='2026-10-14T10:00:00+08:00')
    for kind in ['session_start', 'session_summary', 'workflow_observation']:
        _source(tmp_path, pid, kind, '2026-10-14T10:01:00+08:00', event_type=kind)
    compile_federated_memory(tmp_path)
    report = context.build(tmp_path, tool='codex', project_path=str(project))
    assert report.data['active_handoff']['handoff_id'] == packet.handoff_id


def test_same_task_new_evidence_does_not_retire_handoff(tmp_path):
    project, pid = _setup(tmp_path)
    packet = _handoff(tmp_path, pid, timestamp='2026-10-14T10:00:00+08:00', task_id='installation')
    _source(tmp_path, pid, 'same-task', '2026-10-14T10:01:00+08:00')
    compile_federated_memory(tmp_path)
    report = context.build(tmp_path, tool='codex', project_path=str(project))
    assert report.data['active_handoff']['handoff_id'] == packet.handoff_id


@pytest.mark.parametrize('format', ['markdown', 'json'])
def test_context_budget_retains_latest_task_and_source_before_raw_history(tmp_path, format):
    project, pid = _setup(tmp_path)
    source = _source(tmp_path, pid, 'large-task', '2026-10-14T10:00:00+08:00',
                     verification=['Observed output: ' + 'huge nested payload ' * 800 + 'FINAL FAILURE'],
                     risks=['Assistant report (unverified): ' + 'unverified detail ' * 300])
    rebuild_project_pages(tmp_path)
    compile_federated_memory(tmp_path)
    before = _hash_sources(tmp_path)
    report = context.build(tmp_path, tool='claude-code', project_path=str(project), format=format)
    assert len(report.markdown) <= context.MAX_CONTEXT_CHARS
    assert source.relative_to(tmp_path).as_posix() in report.markdown
    assert 'FINAL FAILURE' in report.markdown
    assert 'Install deterministic organizer' in report.markdown
    assert before == _hash_sources(tmp_path)


def test_many_sources_keep_task_and_explicit_full_record_locator(tmp_path):
    project, pid = _setup(tmp_path)
    for index in range(30):
        _source(tmp_path, pid, f'event-{index:02d}', '2026-10-14T10:00:00+08:00')
    compile_federated_memory(tmp_path)
    report = context.build(tmp_path, tool='claude-code', project_path=str(project), format='json')
    payload = json.loads(report.markdown)
    record = next(claim for claim in payload['unified_memory']['claims'] if claim['kind'] == 'workflow_record')
    assert len(report.markdown) <= context.MAX_CONTEXT_CHARS
    assert len(record['evidence_ids']) == 4
    assert record['context_omitted_items']['evidence_ids'] == 26
    assert len(record['provenance']) == 4
    assert record['context_omitted_items']['provenance'] == 26
    assert 'state/federation/releases/' in record['full_record_source']


def test_explicit_source_order_keeps_steps_without_inferring_more(tmp_path):
    project, pid = _setup(tmp_path)
    _source(tmp_path, pid, 'explicit', '2026-10-14T10:00:00+08:00', steps=['Inspect original', 'Apply patch', 'Verify'])
    compile_federated_memory(tmp_path)
    report = context.build(tmp_path, tool='claude-code', project_path=str(project))
    assert 'Explicit source steps only.' in report.markdown
    assert '- steps: Inspect original' in report.markdown
    assert '- steps: Apply patch' in report.markdown
    assert '- steps: Verify' in report.markdown
    assert 'No source-backed step order' not in report.markdown


@pytest.mark.parametrize('format', ['markdown', 'json'])
def test_task_context_preserves_shared_rule_and_prior_project_constraints(tmp_path, format):
    project, pid = _setup(tmp_path)
    rules = tmp_path / 'raw/tool-snapshots/codex/current/agents.md'
    rules.parent.mkdir(parents=True)
    rules.write_text('scope: global\n- Never push.\n')
    _source(tmp_path, pid, 'prior-policy', '2026-10-14T01:00:00Z', task_id='prior-policy',
            event_type='decision', decisions=['Preserve the offline recovery path'],
            changes=[], verification=[], risks=[], open_questions=['Confirm recovery on the actual host'])
    for index in range(6):
        _source(tmp_path, pid, f'new-{index}', f'2026-10-14T02:0{index}:00Z', task_id=f'new-{index}',
                event_type='verification', decisions=[], changes=[],
                verification=['Observed output: ' + 'nested payload ' * 700 + f'FINAL STATUS {index}'])
    rebuild_project_pages(tmp_path)
    compile_federated_memory(tmp_path)
    before = _hash_sources(tmp_path)
    report = context.build(tmp_path, tool='claude-code', project_path=str(project), format=format, limit=6)
    assert len(report.markdown) <= context.MAX_CONTEXT_CHARS
    assert 'Never push.' in report.markdown
    assert 'Preserve the offline recovery path' in report.markdown
    assert 'Confirm recovery on the actual host' in report.markdown
    assert 'raw/events/processed/synthetic/new-5.json' in report.markdown
    assert 'FINAL STATUS 5' in report.markdown
    assert len([claim for claim in report.data['unified_memory']['claims'] if claim.get('kind') == 'workflow_record']) <= 3
    assert before == _hash_sources(tmp_path)


def test_hundreds_of_source_ids_keep_task_and_consistent_source_subset(tmp_path, monkeypatch):
    project, pid = _setup(tmp_path)
    ids = [f'00000000-0000-0000-0000-{index:012d}' for index in range(350)]
    record = {'kind': 'workflow_record', 'claim_id': 'many-sources', 'record_id': 'many-record',
              'project_id': pid, 'scope': [pid], 'task_id': 'installation', 'session_id': 'native',
              'goal': 'Inspect deterministic installation', 'statement': 'Inspect deterministic installation',
              'evidence_ids': ids, 'changes': ['Keep sources'],
              'source_records': [{'event_id': eid, 'timestamp': '2026-10-14T10:00:00+08:00'} for eid in ids],
              'provenance': [{'event_id': eid, 'source_path': str(tmp_path / f'raw/{eid}.json')} for eid in ids]}
    monkeypatch.setattr(context, 'load_published_memory', lambda *args, **kwargs: {
        'release_id': 'synthetic-large-release', 'claims': [record], 'conflicts': []})
    report = context.build(tmp_path, tool='claude-code', project_path=str(project), format='json')
    projected = json.loads(report.markdown)['unified_memory']['claims'][0]
    assert projected['full_record_source'] == 'state/federation/releases/synthetic-large-release.json'
    assert projected['evidence_ids'][0] == ids[0] and projected['evidence_ids'][-1] == ids[-1]
    assert projected['context_omitted_items']['evidence_ids'] == 346
    assert {item['event_id'] for item in projected['provenance']} == set(projected['evidence_ids'])
    assert {item['event_id'] for item in projected['source_records']} == set(projected['evidence_ids'])
    assert record['evidence_ids'] == ids and len(record['provenance']) == 350


def test_late_failure_and_partial_explicit_sequence_remain_visible(tmp_path):
    project, pid = _setup(tmp_path)
    checks = ['Observed output: check ' + str(i) + ' passed' for i in range(4)] + ['Observed output: FINAL FAILURE; do not publish']
    steps = ['Inspect', 'Edit', 'Check', 'Recover', 'Verify recovery']
    source = _source(tmp_path, pid, 'late-failure', '2026-10-14T10:00:00+08:00',
                     verification=checks, steps=steps)
    before = source.read_bytes()
    compile_federated_memory(tmp_path)
    report = context.build(tmp_path, tool='claude-code', project_path=str(project))
    record = next(row for row in report.data['unified_memory']['claims'] if row['kind'] == 'workflow_record')
    assert record['verification'][-1] == checks[-1]
    assert 'FINAL FAILURE; do not publish' in report.markdown
    assert 'Partial explicit source sequence' in report.markdown
    assert record['context_omitted_items']['verification'] == 1
    assert record['context_omitted_items']['steps'] == 1
    assert source.read_bytes() == before
