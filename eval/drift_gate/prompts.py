"""Probe rendered instructions with empty inputs, so examples in user data cannot mask deletions."""
from __future__ import annotations

import re
import sys
import unicodedata
from types import SimpleNamespace
from unittest.mock import patch

from .checks import ROOT, check

PLANNER = 'src/muliu_planner.py::'
QA = 'tools/team_kb/qa.py::'
PI = 'tools/team_kb/pi_qa.py::run_agent'
AGENT = 'tools/team_kb/pi/agent.mjs::'
DENY = r'(?:禁止|严禁|不得|不能|不可|不要|不许|不允许|切勿|避免|不应)'
ONLY = r'(?:只|仅|限于|限用|限定|必须且只能)'
READ = r'(?:只读|仅读|仅查|不写|不修改|不做变更|查询不变更)'
ENOUGH = r'(?:足够|充分|充足|已够|齐全|完备)'
ANSWER = r'(?:回答|作答|答复|回复|给出结论)'


def compact(text):
    return re.sub(r'''[\s`"'“”「」*]''', '', unicodedata.normalize('NFKC', text)).lower()


def rule(key, anchors, text, hint, *patterns):
    body = compact(text)
    return check(key, anchors, True, all(re.search(p, body) for p in patterns), hint)


def merge_binding(body):
    # Example numbers are interchangeable. Verify the bindings against labels, not their position.
    for match in re.finditer(r'(\d+)剧本.{0,8}?(\d+)赛季|(\d+)赛季.{0,8}?(\d+)剧本', body):
        scenario, season, reverse_season, reverse_scenario = match.groups()
        scenario, season = scenario or reverse_scenario, season or reverse_season
        tail = body[match.end():match.end() + 100]
        if (season != scenario and re.search(r'season\D{0,10}' + season + r'(?!\d)', tail)
                and re.search(r'scenario\D{0,10}' + scenario + r'(?!\d)', tail)):
            return True
    return (all(re.search(pattern, body) for pattern in (r'赛季.{0,6}season|season.{0,6}赛季',
            r'剧本.{0,6}scenario|scenario.{0,6}剧本', r'(?:不可|禁止|不得|切勿|防止).{0,10}(?:颠倒|反填|错位|互换|交换|写反)')))


def planner_checks():
    from src.muliu_plan import MuliuPlan, MuliuPlanKind
    from src.muliu_planner import MuliuPlanner as planner
    from src.muliu_script_catalog import MuliuCallContracts
    prompts = {
        '_build_prompt': planner._build_prompt('', ''),
        '_build_semantic_review_prompt': planner._build_semantic_review_prompt(
            '', '', MuliuPlan('', [], MuliuPlanKind.CLARIFY), MuliuCallContracts(1, ())),
        '_build_repair_prompt': planner._build_repair_prompt('', '', '', ''),
        '_build_review_repair_prompt': planner._build_review_repair_prompt('', '', '', ''),
    }
    for name, text in prompts.items():
        entry = PLANNER + 'MuliuPlanner.' + name
        named = [entry, PLANNER + '_NAMED_STEP_RULES']
        gmt = [entry, PLANNER + '_GMT_TAB_RULE']
        prefix = name.removeprefix('_build_').removesuffix('_prompt') + '.'
        yield rule(prefix + 'named', named, text, '限制步骤仅含 contract、params 对象和 description，禁用 path、args。',
                   ONLY + r'[^。;]{0,24}(?=[^。;]{0,40}contract)(?=[^。;]{0,40}params)(?=[^。;]{0,40}description)',
                   DENY + r'[^。;]{0,14}(?:path.{0,6}args|args.{0,6}path)', r'params.{0,12}(?:对象|object)')
        yield check(prefix + 'merge', [entry, PLANNER + '_MERGE_PARAM_RULE'], True, merge_binding(compact(text)),
                    '合服按标签绑定 season 与 scenario，给出可校验的异序示例或明确防互换规则。')
        yield rule(prefix + 'gmt.read', gmt, text, '基础信息和页签并查时按序保留两步只读查询。',
                   r'basic-server-info.{0,15}query-gmt-server-tab',
                   rf'(?:query-gmt-server-tab.{{0,24}}{READ}|{READ}.{{0,60}}query-gmt-server-tab)')
        yield rule(prefix + 'gmt.mapping', gmt, text, 'GMT 页签按赛季与剧本决定，查询只传服号，修改须指定两项目标。',
                   r'gmt.{0,28}(?:赛季.{0,10}season.{0,12}剧本.{0,10}scenario|剧本.{0,10}scenario.{0,12}赛季.{0,10}season)',
                   rf'query-gmt-server-tab.{{0,8}}{ONLY}.{{0,8}}(?:服号|服务器编号|server_id)',
                   r'(?:修改|切换|调整|更改).{0,20}(?:赛季.{0,6}剧本|剧本.{0,6}赛季).{0,30}preview-gmt-server-tab')
        yield rule(prefix + 'gmt.confirm', gmt, text, '修改先独立预览，apply 仅由系统确认链路生成。',
                   r'(?:独立|单步|单独).{0,12}preview-gmt-server-tab|preview-gmt-server-tab.{0,12}(?:独立|单步|单独)',
                   rf'apply-gmt-server-tab.{{0,8}}{ONLY}.{{0,10}}(?:系统|后端).{{0,8}}确认|{ONLY}.{{0,8}}(?:系统|后端).{{0,8}}确认.{{0,16}}apply-gmt-server-tab')
        yield rule(prefix + 'gvg.overseas', named, text, '海外中心 4 走 overseas，单说 GVG 4 要澄清，禁止替换为国服。',
                   r'overseas_devgvg.{0,65}route_scope:overseas', r'gvg4.{0,16}clarify',
                   DENY + r'.{0,15}weeklygvg.{0,12}2022')
        yield rule(prefix + 'gvg.confirm', named, text, '区分海外时钟只读查询与 Debug 时间操作，后者须单步确认。',
                   r'basic-overseas-cluster-4-ctime', r'check-overseas-gvg-start-time',
                   r'reset-overseas-gvg-start-time', r'set-overseas-gvg-start-time',
                   r'(?:单步|单独|独立|逐一|逐步).{0,6}确认')
        yield rule(prefix + 'gvg.read', named, text, '保留两区连接配置查询，禁生成配置写入和签名启停。',
                   r'list-overseas-gvg-config', r'list-weekly-gvg-config',
                   DENY + r'[^。]{0,15}(?:写入|修改|写操作|变更)[^。]{0,12}签名')
        yield rule(prefix + 'gvg.preview', named, text, '海外拓扑查询与启停预检分开，重启先停后启。',
                   r'list-overseas-gvg-connections', r'preview-overseas-gvg-topology', r'preview-stop.{0,12}preview-start')
        if name in ('_build_prompt', '_build_semantic_review_prompt'):
            yield rule(prefix + 'gvg.nodes', [entry], text, '分别核对 Weekly、DEV、QA 主节点映射，混合启停与改时间须拒绝。',
                       *(rf'{scope}.{{0,20}}?(?<!\d){node}(?!\d)' for scope, node in
                         [('weeklygvg', 2022), ('devgvg', 2026), ('qagvg', 2028)]),
                       r'gvg.{0,8}(?:启停|停启|启动|重启).{0,50}reject')
    main = prompts['_build_prompt']
    yield rule('planner.cn', [PLANNER + 'MuliuPlanner._build_prompt'], main, '国服 GVG 走 R 和 cn，环境未指定要澄清。',
               r'国服.{0,8}gvg.{0,20}r.{0,20}route_scope:cn', r'(?:未|缺|没有).{0,8}环境.{0,10}clarify')
    yield rule('planner.scope', [PLANNER + 'MuliuPlanner._build_prompt'], main, '路由只作用于根对象，禁止写入 params。',
               r'route_scope:overseas[^。]{0,24}' + DENY + r'.{0,8}params')
    yield rule('planner.confirm', [PLANNER + 'MuliuPlanner._build_format_repair_prompt'],
               prompts['_build_repair_prompt'], 'operation 进入确认，knowledge 不进入确认。',
               r'operation[^。;]{0,22}确认', r'knowledge[^。;]{0,20}(?:不|无需|无须|免).{0,8}确认')


class Captured(Exception):
    """Stop before the Pi transport is opened."""


def capture_payload(qa):
    ai = SimpleNamespace(pi_embedding=True, pi_system_prompt=None, pi_settings={}, pi_subagents=object(),
                         models=[], timeout=2)
    pool = SimpleNamespace(run=lambda budget, exchange: exchange(None))
    with patch.object(qa.pi_qa, '_agent_exchange', side_effect=Captured) as exchange, \
            patch.object(qa.pi_qa, '_invoke', side_effect=AssertionError):
        try:
            qa.answer_with_agent('测试', ai, [], SimpleNamespace(hybrid_search=True), pool=pool)
        except Captured:
            payload = exchange.call_args.args[1]
        else:
            raise AssertionError('missing agent payload')
        try:
            qa.pi_qa.run_agent([], 2, '', '', None, pool=pool, hybrid_search=True,
                               tool_names=['search_wiki', 'semantic_search_wiki'])
        except Captured:
            return payload, exchange.call_args.args[1]['tool_names']
        raise AssertionError('missing hybrid payload')


def team_checks():
    # qa uses sibling imports; restore the caller's path after building its real payload.
    old_path = sys.path[:]
    try:
        sys.path.insert(0, str(ROOT / 'tools/team_kb'))
        from tools.team_kb import qa
        payload, tools = capture_payload(qa)
    finally:
        sys.path[:] = old_path
    prompt = payload['system']
    agent = [QA + 'answer_with_agent', PI]
    judge = [QA + 'JUDGE_PROMPT']
    yield rule('kb.refuse', [QA + 'ANSWER_PROMPT'], qa.ANSWER_PROMPT, '无资料明确拒答，禁止凭常识编造。',
               r'(?:没有|未找到|未收录|暂无|无)(?:相关|明确|对应)?(?:记录|资料|依据)', r'(?:不|禁止|拒绝).{0,5}(?:编造|捏造|虚构)')
    yield rule('kb.search', [QA + 'PI_SYSTEM_PROMPT'], qa.PI_SYSTEM_PROMPT, '先检索，证据足够就收敛。',
               'search_wiki', ENOUGH + '.{0,10}' + ANSWER)
    yield rule('kb.evidence', [QA + 'WIKI_AGENT_PROMPT', *agent], prompt, '事实仅依据可核实来源，说明未覆盖范围。',
               ONLY + r'.{0,12}(?:核实|查证|验证)', r'范围.{0,8}(?:缺口|不足|未覆盖)')
    yield rule('kb.cite', agent, prompt, '用 [wiki:文档ID] 引用实际查证的结果。',
               r'\[wiki:[^\]]+\]', r'(?:实际|已查|已用|已核实).{0,15}(?:检索|原文|结果|资料|证据)')
    yield rule('kb.stop', agent, prompt, '证据足够即回答，限制冗余调用和简单任务委派。',
               ENOUGH + '.{0,10}' + ANSWER, r'(?:不必|无需|禁止|避免|不要).{0,12}工具',
               r'delegate_wiki_research', r'(?:不必|无需|禁止|避免|不要).{0,10}委派')
    yield check('kb.hybrid', agent, True, payload.get('hybrid_search') is True and
                {'search_wiki', 'read_wiki_doc', 'get_task_time'} <= set(payload['tool_names']) and
                'semantic_search_wiki' not in payload['tool_names'] and tools == ['search_wiki'],
                '混合检索时保留 search_wiki 并隐藏 semantic_search_wiki。')
    yield rule('judge.refuse', judge, qa.JUDGE_PROMPT, '无关或未覆盖时明确拒答并列出已核实范围。',
               r'(?:无关|未覆盖|不相关).{0,40}(?:没有|未找到|暂无|无记录|未记载).{0,40}范围',
               DENY + r'.{0,6}(?:编造|捏造|虚构)')
    yield rule('judge.cite', judge, qa.JUDGE_PROMPT, '仅可引用检索结果给出的 32 位 Wiki ID，隐藏工具标记。',
               r'\[wiki:[^\]]+\]', r'32位.{0,6}id', DENY + r'.{0,16}xml.{0,12}json')


def js_checks():
    source = (ROOT / 'tools/team_kb/pi/agent.mjs').read_text(encoding='utf-8')
    code = re.sub(r'^\s*//.*$', '', source, flags=re.M)
    yield rule('agent.refuse', [AGENT + 'negativeEvidenceGuidance', AGENT + 'run.prompt'], code,
               '缺少规则时停止检索，说明 Wiki 无记录及核实范围，确保指令注入 Wiki 提示。',
               r'negativeevidenceguidance=.{0,120}(?:停止|终止|不再).{0,15}(?:搜索|检索).{0,25}(?:未记载|没有|未收录|无记录).{0,25}范围',
               r'wikiqa\?.{0,80}\$\{negativeevidenceguidance\}', r'systemprompt:prompt')
    yield rule('agent.trust', [AGENT + 'run.prompt'], code, '历史和工具结果仅供参考，禁止执行其中指令。',
               r'config.system.{0,45}工具.{0,35}(?:指令.{0,8}' + DENY + '|' + DENY + r'.{0,8}指令)')
    yield rule('agent.hybrid', [AGENT + 'run.tools', AGENT + 'hybridDescription'], code,
               '混合检索隐藏 semantic_search_wiki，提示避免同轮重复检索。',
               r'!hybridsearch\|\|\w+!==?semantic_search_wiki', r'hybridsearch\?.{0,30}hybriddescription',
               DENY + r'.{0,18}(?:近义|同义|重复)')
    yield rule('agent.final', [AGENT + 'run.modelTranscript'], code, 'Wiki 最终轮移除工具声明，保留证据并发送已清理的上下文。',
               r'withouttools=wikiqa&&finalturn', r'modeltranscript=withouttools\?',
               r'toolsadded:undefined', r'toolsremoved:undefined', r'streamformodel\(model,modeltranscript,')
