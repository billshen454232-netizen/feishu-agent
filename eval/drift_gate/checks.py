"""Offline checks. Report locations and predicates, never secrets or exception text."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CAT = 'config/muliu_script_catalog.md'
ENV = 'config/server_environments.json'
MANIFEST = 'deployment/gs1/muliu_runner_manifest.json'
INDEX = 'src/muliu_catalog_index.py::CatalogModeIndex'
CONTRACTS = 'src/muliu_script_catalog.py::parse_call_contracts'
EXAMPLES = {'config/config.example.json': 'local', 'config/config.gateway.example.json': 'gateway'}


def check(key, anchors, expected, actual, hint):
    return dict(id=key, source_anchors=anchors, expected=expected, actual=actual,
                passed=actual == expected, ai_fix_hint=hint)


def guarded(key, anchors, build, *args):
    try:
        yield from build(*args)
    except Exception as exc:
        yield check(key + '.load', anchors, 'loadable', type(exc).__name__,
                    '检查锚点处的文件、结构与构造入口，修复后重跑该维度。')


SECRET = re.compile(
    r'\b(?:sk-[\w-]{16,}|gh[pousr]_[\w-]{24,}|AKIA[A-Z0-9]{16}|Bearer\s+[\w.~-]{24,})'
    r'|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|[?&](?:key|token)=[\w-]{16,}'
    r'''|["']?(?:api_key|app_secret|worker_token|verification_token|encrypt_key|password|access_token|client_secret)["']?\s*[:=]\s*["'][a-z0-9_./+=~-]{16,}["']''',
    re.I | re.ASCII,
)


def credential_lines(text):
    return [i for i, line in enumerate(text.splitlines(), 1) if SECRET.search(line)]


def unsafe_fields(value, path=''):
    if isinstance(value, list):
        for i, item in enumerate(value):
            yield from unsafe_fields(item, f'{path}[{i}]')
    elif isinstance(value, dict):
        for key, item in value.items():
            field = f'{path}.{key}'.lstrip('.')
            if re.search(r'(?:secret|token|password|api_key|encrypt_key|private_key)$', key, re.I) and item:
                if not isinstance(item, str) or not re.fullmatch(
                    r'(?:填写|若部署|第一版暂不支持).+|(?:模型[A-Z]|MiniMax) API Key|(?:x+|<[^>]+>|\$\{\w+\})', item, re.I
                ):
                    yield field
            yield from unsafe_fields(item, field)
    elif isinstance(value, str) and 'webhook' in path and '?key=' in value:
        if not re.fullmatch(r'(?:默认|国服|港澳台|抄送)群key(?:（.*）)?', value.partition('?key=')[2]):
            yield path


def example_checks(filename, role):
    from src.config import load_config
    path = ROOT / filename
    anchors = [filename, 'src/config.py::load_config']
    text = path.read_text(encoding='utf-8')
    raw = json.loads(text)
    yield check(role + '.placeholders', anchors, {'fields': [], 'lines': []},
                {'fields': sorted(unsafe_fields(raw)), 'lines': credential_lines(text)},
                '将命中的字段替换为示例占位符，检查是否需要轮换凭据。')
    cfg = load_config(path)
    fields = {
        'runtime.role': (role, cfg.runtime.role), 'job_queue.enabled': (True, cfg.job_queue.enabled),
        'muliu.enabled': (True, cfg.muliu.enabled), 'muliu.script_catalog_path': (CAT, cfg.muliu.script_catalog_path),
        'execution_interpretation.server_environments_path': (ENV, cfg.execution_interpretation.server_environments_path),
        'muliu.confirmation_prefix': ('确认执行', cfg.muliu.confirmation_prefix),
        'muliu.confirmation_timeout_seconds': (600, cfg.muliu.confirmation_timeout_seconds),
    }
    bad = [k for k, (expected, parsed) in fields.items() if parsed != expected or
           raw.get(k.split('.')[0], {}).get(k.split('.')[1]) != expected]
    for key in ('runtime.worker_token', 'feishu.app_id', 'feishu.app_secret'):
        section, name = key.split('.')
        if not raw.get(section, {}).get(name) or not getattr(getattr(cfg, section), name):
            bad.append(key)
    models = raw.get('ai', {}).get('models', [])
    if not models or len(models) != len(cfg.ai.models) or not all(
            row.get(k) and row[k] == getattr(model, k) for row, model in zip(models, cfg.ai.models)
            for k in ('model', 'api_key', 'base_url')):
        bad.append('ai.models')
    yield check(role + '.schema', anchors, [], bad,
                f'按 {role} 角色恢复列出的字段及解析结果，核对目录、环境路径和确认配置。')


def mapping_checks():
    from src.server_environments import ServerEnvironments
    from src.environment_catalog import ENVIRONMENT_BEGIN, ENVIRONMENT_END
    env = ServerEnvironments.load(ROOT / ENV)
    text = (ROOT / CAT).read_text(encoding='utf-8')
    section = text.split(ENVIRONMENT_BEGIN)[1].split(ENVIRONMENT_END)[0]
    rows = re.findall(r'^- `([^`]+)`：`([^`]+)`\s*$', section, re.M)
    wanted = Counter((m.name, server) for m in env.all_mappings() for server in m.server_ids)
    found = Counter((name, server) for name, ids in rows for server in ids.split(','))
    anchors = [ENV + '::regions/environments,groups', CAT + '::ENVIRONMENT_MAPPING']
    fix = '核实注册表后运行 python tools/sync_hotfix_planner_catalog.py --write'
    for key, missing in [('missing', wanted - found), ('ghost', found - wanted)]:
        yield check('servers.' + key, anchors, [], sorted(f'{n}/{s}' for n, s in missing.elements()), fix)
    lines = [line[2:] for line in section.splitlines() if line.startswith('- ') and ' GVG（' in line]
    yield check('servers.gvg', [ENV + '::gvg_clusters', anchors[1]], list(env.gvg_context_lines()), lines, fix)


def config_catalog_manifest():
    for name, option in [('sync_hotfix_planner_catalog', ' --write'), ('generate_runner_manifest', '')]:
        tool = f'tools/{name}.py'
        result = subprocess.run([sys.executable, '-B', tool, '--check'], cwd=ROOT, timeout=30,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        yield check(name, [tool + ' --check', CAT, MANIFEST] + ([ENV] if option else []), 0,
                    result.returncode, f'核实来源后运行 python {tool}{option} 并复查差异。')
    yield from guarded('servers', [CAT, ENV], mapping_checks)
    for filename, role in EXAMPLES.items():
        yield from guarded(role, [filename, 'src/config.py::load_config'], example_checks, filename, role)


def safe_read(contract, mode):
    """Write-only modes fail closed. Mixed scripts also require a query or preview argv."""
    name, args = contract['name'], contract['args']
    if mode in ('A', 'G', 'I'):
        return name.startswith(('basic-', 'startup-failure-diagnosis', 'batch-servers-version-query'))
    if mode == 'H':
        return name in {'single-server-patch-list-check', 'two-server-patch-list-compare'} and args[-1:] == ['-ck']
    if mode == 'S':
        return (name, args[0]) in {('query-gmt-server-tab', 'query'), ('preview-gmt-server-tab', 'preview')}
    if mode == 'T':
        return contract.get('backend') == 'gmt_season' and contract.get('route_scopes') == ['overseas'] and (
            (name, args[0]) in {
                ('query-overseas-season-status', 'query-status'),
                ('preview-overseas-season-prep', 'preview-prep'),
                ('preview-overseas-season-match', 'preview-match'),
                ('preview-overseas-season-durations', 'preview-durations'),
            }
        )
    if mode == 'R':
        if name.startswith('list-'):
            return args[0] == 'list'
        choices = contract['variables'].get(args[0].strip('{}'), args[0]).split('|')
        return name.startswith('preview-') and all(re.fullmatch(r'preview-[a-z-]+', x) for x in choices)
    return False


def snapshot_checks(label, text, index):
    from src.hotfix_thresholds import HOTFIX_PATH
    from src.muliu_catalog_index import parse_catalog_sections
    from src.muliu_plan import MuliuPlan, MuliuStep
    from src.muliu_script_catalog import parse_call_contracts
    sections = parse_catalog_sections(text)
    rows = sections.contracts_json['contracts']
    anchors = [CAT + '::MULIU_CALL_CONTRACTS', INDEX]
    if label != 'static':
        anchors.append('src/hotfix_thresholds.py::ThresholdStore.render_planner_catalog')
    names = Counter(c['name'] for c in rows)
    yield check(label + '.duplicates', anchors, [], sorted(n for n in names if names[n] > 1), '为重名合同分配唯一 name。')
    modes = index.valid_modes(text)
    owned = [(m.mode_id, c) for m in sections.modes for c in m.contracts]
    problems = [c['name'] for c in sections.unassigned_contracts]
    for mode, c in owned:
        plan = MuliuPlan('', [MuliuStep(c['path'], [], '')])
        if index.resolve_plan_modes(text, plan) != (mode,):
            problems.append(c['name'])
    expected = dict(contracts=len(rows), unresolved=[], unique_modes=True, nonempty=True, indexed=True)
    actual = dict(contracts=len(owned), unresolved=sorted(problems), unique_modes=len(set(modes)) == len(modes),
                  nonempty=bool(rows and modes), indexed=set(modes) == {m for m, _ in owned})
    yield check(label + '.ownership', anchors, expected, actual, '核对模式标题与脚本路径，消除孤儿、跨模式冲突及重复模式。')
    bad_regex = []
    for c in rows:
        for key, pattern in c['variables'].items():
            try:
                re.compile(pattern)
            except (re.error, TypeError, OverflowError):
                bad_regex.append(f"{c['name']}.variables.{key}")
    yield check(label + '.regex', anchors + [CONTRACTS], [], sorted(bad_regex), '修复指定合同变量的正则。')
    unsafe = [c['name'] for m, c in owned if c['risk'] == 'read' and not safe_read(c, m)]
    yield check(label + '.risk', anchors, [], sorted(unsafe), '写操作恢复 risk=write，混合脚本仅放行查询或预检参数。')
    hotfix = [c for m, c in owned if m == 'O' and c['path'] == HOTFIX_PATH]
    yield check(label + '.hotfix', anchors, 0 if label == 'empty' else 4, len(hotfix), '核查模式 O 的静态替换、启用和清空逻辑。')
    if label == 'active' and not bad_regex:
        valid = all(re.fullmatch(c['variables'].get('key', ''), 'drift_limit') and
                    not re.fullmatch(c['variables']['key'], 'unregistered') for c in hotfix)
        yield check(label + '.keys', anchors, True, bool(hotfix) and valid, '动态合同 key 只接受启用项。')
    parsed = parse_call_contracts(text)
    parsed_names = Counter(c.name for c in parsed.contracts)
    yield check(label + '.parser', anchors + [CONTRACTS], {'missing': [], 'extra': []},
                {'missing': sorted((names - parsed_names).elements()), 'extra': sorted((parsed_names - names).elements())},
                '检查机器合同与索引可见集合是否一致。')


def folding_index_contract():
    from src.hotfix_thresholds import ThresholdStore
    from src.muliu_catalog_index import CatalogModeIndex
    from src.muliu_script_catalog import MuliuScriptCatalog
    text = MuliuScriptCatalog(ROOT / CAT).read()
    index = CatalogModeIndex()
    try:
        yield from guarded('static', [CAT, INDEX, CONTRACTS], snapshot_checks, 'static', text, index)
        for label, active in [('active', [{'key': 'drift_limit', 'name': '测试', 'description': '', 'aliases': []}]),
                              ('empty', [])]:
            store = ThresholdStore(':memory:')
            store.active = lambda: active
            rendered = store.render_planner_catalog(text)
            yield from guarded(label, [CAT, INDEX, CONTRACTS, 'src/hotfix_thresholds.py::_planner_contracts'],
                               snapshot_checks, label, rendered, index)
    finally:
        # The in-memory FTS snapshot has no public close method.
        if index._connection is not None:
            index._connection.close()


def prompt_guardrail():
    from .prompts import planner_checks, team_checks, js_checks
    yield from guarded('planner', ['src/muliu_planner.py::MuliuPlanner'], planner_checks)
    yield from guarded('team', ['tools/team_kb/qa.py::answer_with_agent', 'tools/team_kb/pi_qa.py::run_agent'], team_checks)
    yield from guarded('agent', ['tools/team_kb/pi/agent.mjs::run'], js_checks)


def repo_hygiene():
    from .hygiene import hygiene_checks
    yield from hygiene_checks()


def probes():
    from .hygiene import pytest_probe
    yield from pytest_probe()


DIMENSIONS = {
    'config_catalog_manifest': (config_catalog_manifest, [CAT, ENV, MANIFEST]),
    'folding_index_contract': (folding_index_contract, [CAT, INDEX, CONTRACTS]),
    'prompt_guardrail': (prompt_guardrail, ['src/muliu_planner.py', 'tools/team_kb/qa.py']),
    'repo_hygiene': (repo_hygiene, ['pytest.ini', 'eval/', 'src/']),
}
