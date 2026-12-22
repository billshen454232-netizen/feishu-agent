"""In-memory mutations only. Never edit a checkout to make a gate fail."""
from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from eval.drift_gate import checks, hygiene, prompts, runner
from src import muliu_planner
from src.muliu_catalog_index import parse_catalog_sections


def cli(*args):
    result = subprocess.run([sys.executable, '-B', '-m', 'eval.drift_gate', *args], cwd=checks.ROOT,
                            capture_output=True, encoding='utf-8', timeout=60)
    assert result.returncode in (0, 1), result.stderr
    return result.returncode, json.loads(result.stdout)


def substitute(monkeypatch, filename, transform):
    target = checks.ROOT / filename
    read = Path.read_text

    def changed(self, *args, **kwargs):
        text = read(self, *args, **kwargs)
        return transform(text) if self == target else text

    monkeypatch.setattr(Path, 'read_text', changed)


def failures(rows):
    return {r['id']: r['actual'] for r in rows if not r['passed']}


@pytest.mark.parametrize('dimension', checks.DIMENSIONS)
def test_repository_gate(dimension):
    report = runner.run(dimension)
    assert report['summary']['total'] > 0
    assert list(report['by_dimension']) == [dimension]
    assert not failures(report['checks'])
    assert len(runner.outcomes(report)) == len(report['checks'])
    for row in report['checks']:
        assert row['source_anchors'] and row['ai_fix_hint'] and row['expected'] == row['actual']
        assert row['dimension'] == dimension + '_drift'


def test_example_paths_and_secret_redaction(monkeypatch):
    marker = 'sk-' + 'synthetic' * 4

    def change(text):
        data = json.loads(text)
        data['muliu']['script_catalog_path'] = 'wrong.md'
        data['ai']['models'][0]['api_key'] = marker
        return json.dumps(data)

    filename = 'config/config.gateway.example.json'
    substitute(monkeypatch, filename, change)
    rows = list(checks.example_checks(filename, 'gateway'))
    bad = failures(rows)
    assert bad['gateway.schema'] == ['muliu.script_catalog_path']
    assert bad['gateway.placeholders']['fields'] == ['ai.models[0].api_key']
    assert marker not in json.dumps(rows)


def test_server_membership_both_directions(monkeypatch):
    substitute(monkeypatch, checks.CAT, lambda text: text.replace('`2003,2005,', '`99999999,2005,', 1))
    bad = failures(checks.mapping_checks())
    assert bad['servers.missing'] == ['国服weekly环境/2003']
    assert bad['servers.ghost'] == ['国服weekly环境/99999999']


@pytest.mark.parametrize('mutation,rule', [('orphan', 'ownership'), ('duplicate', 'duplicates'),
                                            ('regex', 'regex'), ('write', 'risk')])
def test_contract_mutation(monkeypatch, mutation, rule):
    def change(text):
        sections = parse_catalog_sections(text)
        rows = sections.contracts_json['contracts']
        if mutation == 'orphan':
            rows[0]['path'] = '/home/serverGeneralScript/absent'
        elif mutation == 'duplicate':
            rows[1]['name'] = rows[0]['name']
        elif mutation == 'regex':
            rows[0]['variables']['server_id'] = '['
        else:
            next(c for c in rows if c['name'] == 'clear-server')['risk'] = 'read'
        block = '<!-- MULIU_CALL_CONTRACTS\n' + json.dumps(sections.contracts_json) + '\nMULIU_CALL_CONTRACTS -->'
        return text.replace(sections.contracts_text, block)

    substitute(monkeypatch, checks.CAT, change)
    bad = failures(checks.folding_index_contract())
    for snapshot in ('static', 'active', 'empty'):
        assert snapshot + '.' + rule in bad


def test_regenerated_write_is_guarded(monkeypatch):
    from src.hotfix_thresholds import ThresholdStore
    original = ThresholdStore.render_planner_catalog

    def wrong_risk(self, text):
        result = original(self, text)
        return re.sub(r'("name": "hotfix-server-threshold"[^}]*?"risk": )"write"', r'\1"read"', result)

    monkeypatch.setattr(ThresholdStore, 'render_planner_catalog', wrong_risk)
    assert failures(checks.folding_index_contract()) == {'active.risk': ['hotfix-server-threshold']}


@pytest.mark.parametrize('attr,remove,suffix', [
    ('_NAMED_STEP_RULES', r'\bpath\b', '.named'),
    ('_NAMED_STEP_RULES', 'list-weekly-gvg-config', '.gvg.read'),
    ('_GMT_TAB_RULE', 'apply-gmt-server-tab', '.gmt.confirm'),
    ('_GMT_TAB_RULE', 'basic-server-info', '.gmt.read'),
    ('_MERGE_PARAM_RULE', r'(?s).+', '.merge'),
])
def test_rendered_prompt_rule_deletion(monkeypatch, attr, remove, suffix):
    monkeypatch.setattr(muliu_planner, attr, re.sub(remove, '', getattr(muliu_planner, attr)))
    bad = failures(prompts.planner_checks())
    assert len(bad) == 4 and all(key.endswith(suffix) for key in bad)


def test_rewording_and_swapped_values(monkeypatch):
    monkeypatch.setattr(muliu_planner, '_MERGE_PARAM_RULE', '请逐项对应标签，77剧本2赛季应填 scenario=77，season=2。')
    monkeypatch.setattr(muliu_planner, '_NAMED_STEP_RULES',
                        muliu_planner._NAMED_STEP_RULES.replace('只允许', '仅可提供').replace('不得输出', '禁止返回'))
    assert not failures(prompts.planner_checks())
    monkeypatch.setattr(muliu_planner, '_MERGE_PARAM_RULE', '77剧本2赛季，scenario=2，season=77。')
    assert 'prompt.merge' in failures(prompts.planner_checks())


def test_kb_refusal_and_citation_removal(monkeypatch):
    from tools.team_kb import qa
    monkeypatch.setattr(qa, 'JUDGE_PROMPT', '请依据检索结果作答。')
    assert set(failures(prompts.team_checks())) == {'judge.refuse', 'judge.cite'}


def test_hidden_tool_declaration(monkeypatch):
    substitute(monkeypatch, 'tools/team_kb/pi/agent.mjs', lambda text: text.replace('toolsAdded', 'omitted'))
    assert failures(prompts.js_checks()) == {'agent.final': False}


def test_eval_credentials_only_return_line_numbers():
    assert checks.credential_lines('safe\n' + 'api_key = "' + 'synthetic' * 4 + '"') == [2]


def test_baseline_cli(tmp_path):
    baseline = tmp_path / 'report.json'
    args = ('--dimension', 'prompt_guardrail')
    assert cli(*args, '--output', baseline)[0] == 0
    data = json.loads(baseline.read_text(encoding='utf-8'))
    data['timing'] = {}
    baseline.write_text(json.dumps(data), encoding='utf-8')
    code, result = cli(*args, '--baseline', baseline)
    assert code == 0 and not result['diff']['drift']
    data['checks'][0]['actual'] = False
    baseline.write_text(json.dumps(data), encoding='utf-8')
    code, result = cli(*args, '--baseline', baseline)
    assert code == 1 and result['diff']['changed_outcomes'] == [data['checks'][0]['id']]


def test_live_regression_and_removed_checks(monkeypatch, tmp_path, capsys):
    old = runner.run('prompt_guardrail')
    baseline = tmp_path / 'old.json'
    baseline.write_text(json.dumps(old), encoding='utf-8')
    monkeypatch.setattr(muliu_planner, '_MERGE_PARAM_RULE', '')
    assert runner.main(['--dimension', 'prompt_guardrail', '--baseline', str(baseline)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert 'prompt_guardrail.prompt.merge' in report['diff']['regressions']
    changed = copy.deepcopy(old)
    removed = changed['checks'].pop()
    changed['checks'][0]['passed'] = False
    diff = runner.compare(changed, old)
    assert diff['drift'] and diff['added'] == [removed['id']]
    assert diff['improvements'] == [old['checks'][0]['id']]
    assert runner.compare(old, changed)['removed'] == [removed['id']]


@pytest.mark.parametrize('settings,isolated', [({}, False), ({'testpaths': 'tests'}, True),
                         ({'testpaths': 'tests tmp_test'}, False), ({'norecursedirs': 'tmp_*'}, True)])
def test_collection_policy(settings, isolated):
    assert hygiene.isolates_tmp(settings) is isolated


def test_probes_stable_and_read_only():
    def snapshot():
        files = [checks.ROOT / name for name in ('pytest.ini', checks.CAT, checks.ENV, checks.MANIFEST, *checks.EXAMPLES)]
        for folder in ('eval', 'src', 'tests', 'tools'):
            for directory, dirs, names in (checks.ROOT / folder).walk():
                dirs[:] = [d for d in dirs if d not in ('node_modules', '.git')]
                files.extend(directory / n for n in names if n.endswith(('.py', '.pyc', '.mjs')))
        return {p: p.stat().st_mtime_ns for p in files}

    before = snapshot()
    code, first = cli('--probes')
    second_code, second = cli('--probes')
    assert before == snapshot()
    assert code == second_code == int(not hygiene.isolates_tmp(hygiene.pytest_settings()))
    first.pop('timing')
    second.pop('timing')
    assert first == second and first['summary']['failed'] == code
    if code:
        assert first['checks'][0]['id'] == 'repo_hygiene.pytest.tmp_test'
