#!/usr/bin/env python3
"""Deterministic organization quality against frozen, independently authored gold.

Uses only temporary synthetic roots. No user data, model judges, network, or IDE
invocation. --source-root chooses product code; this scorer/fixture stay fixed.
A scenario passes only if every assertion passes. Counts always include failures.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import hashlib
import importlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import types
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/organization-quality.json'


def load_fixture():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


def text_identity(value):
    # Presentation cleanup is independent of product normalization. Preserve
    # identifier case/operators/underscores: those can change technical meaning.
    return ' '.join(value.replace('**','').replace('`','').split()).rstrip('.!?')


def score_case(case, actual):
    gold = case['gold']
    kind = case['kind']
    if actual.get('error'):
        return {'execution':False}
    if kind == 'federation':
        wanted = Counter((text_identity(row['statement']),row['state'],tuple(sorted(row['sources'])))
                         for row in gold['rows'])
        observed = Counter((text_identity(row['statement']),row['state'],tuple(sorted(row['sources'])))
                           for row in actual['rows'])
        # Strict complete-set equality prevents all-unknown/all-preserved gaming.
        return {'facts_and_states':Counter((k[0],k[1]) for k in wanted.elements()) ==
                Counter((k[0],k[1]) for k in observed.elements()),
                'sources':wanted == observed,'raw_unchanged':actual.get('raw_unchanged',True),
                'idempotent':actual.get('idempotent',True)}
    if kind == 'entry':
        return {'tail_preserved':all(t in actual['text'] for t in gold['required_text']),
                'sources':set(actual['source_ids']) == set(gold['source_ids']),
                'raw_unchanged':actual.get('raw_unchanged',True)}
    if kind == 'workflow':
        return {'sources':set(actual['source_ids']) == set(gold['source_ids']),
                'source_order_only':actual['steps'] == gold['steps'],
                'categories':all(actual['fields'].get(k) == v for k,v in gold['fields'].items()),
                'automatic':actual['automatic'] is gold['automatic'],
                'published':actual['published']}
    if kind == 'recall':
        return {'target_recall':set(gold['source_ids']) <= set(actual['source_ids']),
                'no_unrelated':set(actual['source_ids']) <= set(gold['source_ids']),
                'coverage':actual['coverage'] == gold['coverage'],
                'source_paths':actual.get('source_paths_valid',True)}
    if kind == 'config':
        return {'hard_disabled':actual['usable'] is gold['usable'],
                'zero_model_calls':actual['model_calls'] == 0}
    raise ValueError(f'Unknown case kind: {kind}')


def write_json(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def seed_events(root, events):
    for event in events:
        payload = {'schema_version':2,'timestamp':'2020-01-02T12:00:00+00:00',
                   'importance':'project','privacy':'sanitized',**event}
        write_json(root / 'raw/events/processed/2020-01-02' / f"{event['event_id']}.json",payload)


def evaluate_case(case, root):
    inputs = case['inputs']
    kind = case['kind']
    if kind == 'federation':
        from flowmory.memory_federation import compile_federated_memory, CLAIMS_PATH
        paths={}
        for source in inputs['sources']:
            path = root / 'raw/tool-snapshots' / source['tool'] / 'current' / f"{source['id']}.md"
            path.parent.mkdir(parents=True,exist_ok=True)
            metadata='\n'.join(f'{k}: {v}' for k,v in source['metadata'].items())
            body=f"---\n{metadata}\n---\n- {source['text']}\n"
            path.write_text(body,encoding='utf-8')
            paths[str(path)] = source['id']
        raw={p:Path(p).read_bytes() for p in paths}
        first=compile_federated_memory(root)
        rows=json.loads((root/CLAIMS_PATH).read_text())['claims']
        visible=[]
        for row in rows:
            if row['status'] not in {'active','conflicted'}: continue
            sources={paths[p] for p in row.get('evidence',[]) if p in paths}
            visible.append(dict(statement=row['statement'],state=row['status'],sources=sorted(sources)))
        second=compile_federated_memory(root)
        return dict(rows=visible,raw_unchanged=all(Path(p).read_bytes()==b for p,b in raw.items()),
                    idempotent=first['release_id']==second['release_id'])
    if kind == 'entry':
        from flowmory.project_memory import event_entry
        event=inputs['event']
        original=json.dumps(event,sort_keys=True)
        _,entry=event_entry(event,evidence_path='raw/events/processed/e1.json')
        return dict(text=entry.text,source_ids=[entry.event_id] if entry.evidence_path else [],
                    raw_unchanged=json.dumps(event,sort_keys=True)==original)
    if kind == 'workflow':
        from flowmory import structured_candidates as structured
        from flowmory.memory_federation import compile_federated_memory
        from flowmory.unified_view import unified_status
        events=inputs['events']
        seed_events(root,events)
        build=getattr(structured,'build_workflow_records',None)
        records=build(events) if build else []
        compile_federated_memory(root)
        status=unified_status(root)
        published=status.get('workflow',{}).get('records',[])
        record=records[0] if len(records)==1 else {}
        if hasattr(record,'to_dict'): record=record.to_dict()
        return dict(source_ids=record.get('evidence_ids',[]),steps=record.get('steps',[]),
                    fields={k:record.get(k,[]) for k in ('decisions','changes','verification','risks','open_questions')},
                    automatic=bool(records) and record.get('state') not in {'pending_review','pending_analysis'},
                    published=any(set(row.get('evidence_ids',[]))==set(case['gold']['source_ids'])
                                  for row in published))
    if kind == 'recall':
        import flowmory.recall as recall
        from flowmory.project_id import ProjectIdResolution
        seed_events(root,inputs['events'])
        project=root/'project'; project.mkdir()
        # Only external project identity resolution is fixed. Real loader,
        # matcher, evidence arbitration and coverage run unmodified.
        with patch.object(recall,'record_project',return_value=ProjectIdResolution('project-a','local',toplevel=str(project))):
            packet=recall.build_recall_packet(root,inputs['question'],project_path=str(project),limit=5,
                                             now='2020-01-03T12:00:00+00:00')
        return dict(source_ids=sorted({eid for item in packet.evidence for eid in item.source_event_ids}),
                    coverage=packet.coverage,source_paths_valid=all(
                        item.source_paths and all((root/p).is_file() for p in item.source_paths)
                        for item in packet.evidence))
    if kind == 'config':
        import flowmory.memory_compiler as compiler
        transport = types.ModuleType('httpx')
        transport.HTTPError = OSError
        write_json(root/compiler.CONFIG_PATH,inputs['config'])
        config=compiler.load_analysis_config(root,env=inputs['env'])
        calls=[]
        def blocked(*args,**kwargs):
            calls.append('model_transport'); raise OSError('Quality evaluation blocks external transport')
        transport.post = blocked
        with patch.dict(sys.modules,{'httpx':transport}),patch.object(subprocess,'run',side_effect=blocked):
            compiler.classify_with_provider(config,prompt='Synthetic fixture classification',evidence=[],cache_root=root)
        return dict(usable=config.is_usable()[0],model_calls=len(calls))
    raise ValueError(kind)


def summarize(results):
    groups={}
    for dimension in ('family','split'):
        buckets=defaultdict(list)
        for row in results: buckets[row[dimension]].append(row)
        groups[dimension]={key:{'passed':sum(r['passed'] for r in rows),'total':len(rows),
            'assertions_passed':sum(sum(r['checks'].values()) for r in rows),
            'assertions_total':sum(len(r['checks']) for r in rows)} for key,rows in sorted(buckets.items())}
    family_split=defaultdict(list)
    for row in results: family_split[f"{row['family']}/{row['split']}"].append(row)
    groups['family_split']={key:{'passed':sum(r['passed'] for r in rows),'total':len(rows)} for key,rows in sorted(family_split.items())}
    recall=[r for r in results if r['kind']=='recall']
    true_positive=sum(len(set(r['gold']['source_ids'])&set(r['actual'].get('source_ids',[]))) for r in recall)
    targets=sum(len(r['gold']['source_ids']) for r in recall)
    returned=sum(len(r['actual'].get('source_ids',[])) for r in recall)
    federation=[r for r in results if r['kind']=='federation']
    merged_wrong=sum(1 for r in federation for actual in r['actual'].get('rows',[])
                     if len(actual['sources'])>1 and not any(set(actual['sources'])<=set(g['sources']) for g in r['gold']['rows']))
    no_answer=[r for r in recall if not r['gold']['source_ids']]
    workflow=[r for r in results if r['kind']=='workflow']
    groups['quality_counts']={
        'retrieval_correct_sources':true_positive,'retrieval_expected_sources':targets,
        'retrieval_returned_sources':returned,'retrieval_unrelated_sources':returned-true_positive,
        'no_answer_cases_correct':sum(not r['actual'].get('source_ids',[]) for r in no_answer),'no_answer_cases':len(no_answer),
        'wrong_merge_groups':merged_wrong,
        'workflow_automatic_correct':sum(r['passed'] for r in workflow),'workflow_expected':len(workflow),
        'preserved_tails':sum(r['checks'].get('tail_preserved',False) for r in results if r['kind']=='entry'),
        'expected_tails':sum(r['kind']=='entry' for r in results),
        'hard_disabled_configs':sum(r['checks'].get('hard_disabled',False) for r in results if r['kind']=='config'),
        'config_cases':sum(r['kind']=='config' for r in results),
        'blocked_model_transport_attempts':sum(r['actual'].get('model_calls',0) for r in results)}
    return groups


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path,default=ROOT)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--split',choices=('dev','holdout','all'),default='all')
    args=parser.parse_args()
    source_root=args.source_root.resolve()
    sys.path.insert(0,str(source_root))
    fixture=load_fixture()
    results=[]
    # Defense in depth: networking is prohibited even if a future adapter tries
    # a different HTTP client. Transport probes above are independently counted.
    with patch.object(socket.socket,'connect',side_effect=OSError('No networking in synthetic evaluation')):
        for case in fixture['cases']:
            if args.split!='all' and case['split']!=args.split: continue
            with tempfile.TemporaryDirectory(prefix='flowmory-quality-') as directory:
                try: actual=evaluate_case(case,Path(directory).resolve())
                except Exception as exc: actual={'error':f'{type(exc).__name__}: {exc}'}
            checks=score_case(case,actual)
            results.append({k:case[k] for k in ('id','name','family','split','kind','gold')}|dict(actual=actual,checks=checks,passed=all(checks.values())))
    report=dict(schema_version=1,fixture_sha256=hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
                scorer_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),source_root=str(source_root),
                limitations=fixture['limitations'],cases_passed=sum(r['passed'] for r in results),cases_total=len(results),
                summary=summarize(results),results=results)
    if args.output: write_json(args.output,report)
    print(json.dumps({k:v for k,v in report.items() if k!='results'},ensure_ascii=False,indent=2))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
