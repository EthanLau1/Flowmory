"""Independent scorer controls; product quality is reported, never redefined here."""
import importlib.util
import hashlib
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/evaluate-organization.py'


def load_evaluator():
    spec = importlib.util.spec_from_file_location('organization_quality', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gold_has_balanced_separate_scenario_ids():
    evaluator = load_evaluator()
    assert hashlib.sha256(evaluator.FIXTURE.read_bytes()).hexdigest() == 'f5e288664dcfcfc76c77607253966ee14b722df58532de5c60ce1358e210dc0d'
    fixture = evaluator.load_fixture()
    cases = fixture['cases']
    assert len(cases) == 128
    assert len({row['id'] for row in cases}) == 128
    assert {row['split'] for row in cases} == {'dev', 'holdout'}
    for family in {row['family'] for row in cases}:
        rows = [row for row in cases if row['family'] == family]
        assert len(rows) == 16
        assert sum(row['split'] == 'dev' for row in rows) == 8
        assert len({row['name'] for row in rows}) == 16


def test_scorer_rejects_wrong_state_source_and_missing_fact():
    evaluator = load_evaluator()
    case = {'kind':'federation','gold':{'rows':[
        {'statement':'Remote backup enabled: yes','state':'active','sources':['s1']}
    ]}}
    good = {'rows':[{'statement':'Remote backup enabled: yes','state':'active','sources':['s1']}]}
    assert all(evaluator.score_case(case, good).values())
    for bad in (
        {'rows':[{'statement':'Remote backup enabled: no','state':'active','sources':['s1']}]},
        {'rows':[{'statement':'Remote backup enabled: yes','state':'conflicted','sources':['s1']}]},
        {'rows':[{'statement':'Remote backup enabled: yes','state':'active','sources':['s2']}]},
        {'rows':[]},
    ):
        assert not all(evaluator.score_case(case, bad).values())


def test_scorer_rejects_extra_unrelated_and_all_unknown():
    evaluator = load_evaluator()
    recall = {'kind':'recall','gold':{'source_ids':['e1'],'coverage':'complete'}}
    assert all(evaluator.score_case(recall,{'source_ids':['e1'],'coverage':'complete'}).values())
    assert not all(evaluator.score_case(recall,{'source_ids':['e1','e2'],'coverage':'complete'}).values())
    assert not all(evaluator.score_case(recall,{'source_ids':[],'coverage':'insufficient'}).values())
    no_answer = {'kind':'recall','gold':{'source_ids':[],'coverage':'insufficient'}}
    assert not all(evaluator.score_case(no_answer,{'source_ids':['e2'],'coverage':'complete'}).values())


def test_workflow_order_and_automatic_coverage_cannot_be_faked():
    evaluator = load_evaluator()
    case = {'kind':'workflow','gold':{'source_ids':['e1'],'steps':[],
        'fields':{'changes':['Edit parser']},'automatic':True}}
    good = {'source_ids':['e1'],'steps':[],'fields':{'changes':['Edit parser']},
            'automatic':True,'published':True}
    assert all(evaluator.score_case(case,good).values())
    for update in ({'steps':['Edit parser']},{'automatic':False},{'published':False},
                   {'fields':{}},{'source_ids':[]}):
        assert not all(evaluator.score_case(case,dict(good,**update)).values())


def test_entry_tail_and_model_calls_are_checked():
    evaluator = load_evaluator()
    entry = {'kind':'entry','gold':{'required_text':['DO NOT DELETE DATA'],'source_ids':['e1']}}
    assert all(evaluator.score_case(entry,{'text':'DO NOT DELETE DATA','source_ids':['e1']}).values())
    assert not all(evaluator.score_case(entry,{'text':'DO DELETE DATA','source_ids':['e1']}).values())
    model = {'kind':'config','gold':{'usable':False}}
    assert all(evaluator.score_case(model,{'usable':False,'model_calls':0}).values())
    assert not all(evaluator.score_case(model,{'usable':False,'model_calls':1}).values())
