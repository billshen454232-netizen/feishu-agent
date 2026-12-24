import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.hotfix_thresholds import HOTFIX_PATH, HotfixPlannerCatalog, ThresholdStore
from src.muliu_catalog_index import (
    CatalogModeIndex, CatalogRecallHintStore, normalize_recall_query, parse_catalog_sections,
)
from src.muliu_plan import MuliuPlan, MuliuStep
from src.muliu_script_catalog import parse_call_contracts

PATH = Path(__file__).parents[1] / 'config' / 'muliu_script_catalog.md'
FULL = PATH.read_text(encoding='utf-8')
IDS = 'A B C D E F G H I J K L M N N2 O Q R S T'.split()


def test_normalize_recall_query():
    text = '  WeeklyGVG\tdevGVG QaGVG GMT GVG PATCH 6001服剧本123 2026-12-15 10:20 2026年12月15日10点 1797357600'
    assert normalize_recall_query(text) == (
        'weeklygvg devgvg qagvg gmt gvg patch <NUM>服剧本<NUM> <TIME> <TIME> <TIME>')
    assert normalize_recall_query('摸鱼 10.2.3.4 8.8.8.8 token=private; password=hunter') == '摸鱼 ;'
    assert normalize_recall_query('Bearer private 6001 2026-12-15 !!!') == ''
    assert normalize_recall_query('api_key=abc') == ''
    assert normalize_recall_query('摸鱼密码=private') == '摸鱼'
    assert normalize_recall_query('摸鱼 fe80::abcd ::abcd 10:20:30') == '摸鱼 <TIME>'
    assert normalize_recall_query('口' * 250) == '口' * 200


def test_hint_upsert_eviction_archive_and_reactivation(tmp_path):
    path = tmp_path / 'nested' / 'hints.db'
    store = CatalogRecallHintStore(path, max_active=2)
    assert not store.record_hint('6001 !!!', ['H'])
    assert not store.record_hint('摸鱼', [])
    assert store.record_hint('摸鱼6001', ['H', 'A', 'H'])
    assert store.record_hint('摸鱼8888', ['A', 'H'])
    card, = store.list_hints()
    assert card['hit_count'] == 2 and json.loads(card['target_modes_json']) == ['A', 'H']
    store.record_hint('打盹', ['B'])
    store.record_hint('喝茶', ['C'])
    assert not store.boost_modes('打盹', IDS)
    assert {c['normalized_query'] for c in store.list_hints() if c['status'] == 'active'} == {'喝茶', '摸鱼<NUM>'}
    assert store.archive_hint(card['id']) and not store.archive_hint(card['id'])
    assert not store.boost_modes('摸鱼9000', IDS)
    store.record_hint('摸鱼7000', ['A', 'H'])
    reopened = CatalogRecallHintStore(path)
    assert reopened.list_hints(1)[0]['hit_count'] == 3
    assert set(reopened.boost_modes('摸鱼7001', ['H'])) == {'H'}
    assert reopened._db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'


@pytest.mark.parametrize('no_fts', [False, True])
def test_hint_similarity_and_disabled_modes(monkeypatch, no_fts):
    if no_fts:
        def missing(self):
            raise sqlite3.OperationalError('no such tokenizer: trigram')
        monkeypatch.setattr(CatalogRecallHintStore, '_init_fts', missing)
    store = CatalogRecallHintStore(':memory:')
    store.record_hint('摸一下鱼鳞6001', ['H', 'REMOVED'])
    boosts = store.boost_modes('摸一下鱼鳞吧8001', IDS)
    assert set(boosts) == {'H'} and 8 <= boosts['H'] <= 12
    assert not store.boost_modes('摸一下脑袋8001', IDS)
    result = CatalogModeIndex().build_folded_catalog(FULL, '关服', top_k=1, hint_boosts=boosts)
    assert result.hint_boosted_modes == result.selected_modes == ('H',)
    store.archive_hint(store.list_hints()[0]['id'])
    assert not store.boost_modes('摸一下鱼鳞吧8001', IDS)
    if store._fts:
        assert store._db.execute('SELECT count(*) FROM recall_hints_fts').fetchone()[0] == 0


def test_hint_concurrent_upsert():
    store = CatalogRecallHintStore(':memory:')
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda i: store.record_hint(f'摸鱼{6000+i}', ['H']), range(40)))
    card, = store.list_hints()
    assert card['hit_count'] == 40


def test_resolve_plan_modes_in_step_order():
    steps = [MuliuStep('/home/serverGeneralScript/' + name, [], '') for name in
             ('cc_patch.py', 'basic_info.sh', 'cc_patch.py', 'unknown.sh')]
    assert CatalogModeIndex().resolve_plan_modes(FULL, MuliuPlan('test', steps)) == ('H', 'A')


@pytest.mark.parametrize('query', [
    '查询海外 GMT 501201 战区赛季阶段', '把海外5012战区的锁名额预告时间设成明天10点',
    '海外 600001 匹配下赛季服务器 6001 剧本16',
    '把海外 6010 的匹配期时长改为 10 分钟，公示期改为 5 分钟', '海外 601001 战区结算预告期改为 2 天',
    '阶段时长', '海外 GMT 结算阶段时长', '公示期时长', '关服时长', '跨服组队期时长', '本服组队期时长',
])
def test_folded_catalog_recalls_season_mode(query):
    folded = CatalogModeIndex().build_folded_catalog(FULL, query, top_k=1)
    assert folded.folded and 'T' in folded.selected_modes
    section = next(m for m in parse_catalog_sections(folded.catalog_text).modes if m.mode_id == 'T')
    assert len(section.contracts) == 7
    assert {'preview-overseas-season-durations', 'apply-overseas-season-durations'} <= {c['name'] for c in section.contracts}


def test_sections_and_unique_ownership():
    sections = parse_catalog_sections(FULL)
    assert sections.preamble == FULL[:FULL.index('### 模式 A：')]
    assert [m.mode_id for m in sections.modes] == IDS
    assert sections.contracts_text in FULL and sections.contracts_json['max_plan_steps'] == 10
    assert '## 维护要求' not in sections.modes[-1].text
    assert '#### ' in next(m.text for m in sections.modes if m.mode_id == 'O')
    assert not sections.unassigned_contracts
    names = [c['name'] for m in sections.modes for c in m.contracts]
    assert len(names) == len(set(names)) == 74
    assert set(names) == {c.name for c in parse_call_contracts(FULL).contracts}
    for mode in sections.modes:
        assert mode.contracts and all(c['path'] in mode.paths for c in mode.contracts)
        assert mode.text in FULL and mode.text.count('### 模式 ') == 1
    gvg = next(m for m in sections.modes if m.mode_id == 'R')
    assert {c['path'].split('/')[-1] for c in gvg.contracts} == {'gvg_connection', 'gvg_topology.py'}


def test_future_contract_is_always_visible():
    sections = parse_catalog_sections(FULL)
    data = sections.contracts_json
    future = dict(data['contracts'][0], name='future', path='/home/serverGeneralScript/future')
    data['contracts'].append(future)
    data['max_plan_steps'] = 12
    text = FULL.replace(sections.contracts_text, '<!-- MULIU_CALL_CONTRACTS\n' + json.dumps(data) + '\nMULIU_CALL_CONTRACTS -->')
    assert parse_catalog_sections(text).unassigned_contracts == (future,)
    result = CatalogModeIndex().build_folded_catalog(text, '关服')
    parsed = parse_call_contracts(result.catalog_text)
    assert result.folded and parsed.max_plan_steps == 12
    assert parsed.contracts[-1].name == 'future'


def test_hotfix_snapshot_rebuild(monkeypatch):
    store = ThresholdStore(':memory:')
    active = [{'key': 'abc_limit', 'name': '例子', 'aliases': [], 'description': '测试'}]
    monkeypatch.setattr(store, 'active', lambda: active)
    catalog = HotfixPlannerCatalog(PATH, store)
    index = CatalogModeIndex()
    for count in (4, 0):
        text = catalog.read()
        sections = parse_catalog_sections(text)
        assert not sections.unassigned_contracts
        mode = next(m for m in sections.modes if m.mode_id == 'O')
        assert len(mode.contracts) == count and all(c['path'] == HOTFIX_PATH for c in mode.contracts)
        result = index.build_folded_catalog(text, '热更')
        assert result.folded and 'O' in result.selected_modes
        assert sum(c.path == HOTFIX_PATH for c in parse_call_contracts(result.catalog_text).contracts) == count
        assert ('abc_limit' in result.catalog_text) == bool(count)
        assert index._digest == hashlib.sha256(text.encode()).hexdigest()
        cached = index._sections
        index.build_folded_catalog(text, '关服')
        assert index._sections is cached
        active.clear()
    assert index.build_folded_catalog(text, '阈值').catalog_text == text


@pytest.mark.parametrize('query,expected', [
    ('关服', 'B'), ('停服', 'B'), ('起服', 'C'), ('拉起', 'C'), ('清档', 'D'), ('清服并配置赛季', 'D E'),
    ('重启', 'B C'), ('查时', 'A F'), ('2010 合到 2018', 'B C N N2'), ('并服', 'N N2 B C'),
    ('合服后关闭合服进程并起服', 'N N2 B C'), ('Weekly GVG 中心服 4 开服时间', 'R A E F'),
    ('查海外 DEV GVG 时间', 'A F R'), ('海外 GVG 4 当前时间', 'A F R'),
    ('海外 DEV GVG NSLG_GVGZONENUM', 'R'), ('QA GVG 2028 开服', 'R F'), ('DEV 中心服 2026', 'R F'), ('当前时间', 'A E F'),
    ('正式开服时间', 'A E F'), ('开服时间', 'A E F'), ('霸业', 'Q'), ('逻辑服', 'J'), ('战区', 'K'),
    ('基础信息', 'A'), ('状态', 'A'), ('剧本', 'A E'), ('版本', 'I'), ('Gmt', 'S'), ('热更', 'O'),
    ('PaTch', 'H'), ('"Patch" OR (x:y*) NEAR() -- ; DROP TABLE modes;', 'H'),
])
def test_recall_order_compression_and_contracts(query, expected):
    result = CatalogModeIndex().build_folded_catalog(FULL, query)
    assert result.folded and result.top_score > 0
    assert set(expected.split()) <= set(result.selected_modes)
    assert len(result.selected_modes) <= 6
    assert result.folded_chars == len(result.catalog_text) < result.original_chars * 0.6
    assert result.catalog_text.count('\n- 模式 ') == len(IDS)
    folded = parse_catalog_sections(result.catalog_text)
    assert [m.mode_id for m in folded.modes] == [k for k in IDS if k in result.selected_modes]
    selected = [m for m in parse_catalog_sections(FULL).modes if m.mode_id in result.selected_modes]
    assert all(m.text in result.catalog_text for m in selected)
    assert {c.name for c in parse_call_contracts(result.catalog_text).contracts} == {
        c['name'] for m in selected for c in m.contracts
    }


@pytest.mark.parametrize('stateless', [False, True])
@pytest.mark.parametrize('query,expected', [
    ('5201服在哪个页签', ('S',)), ('查询海外5201的GMT页签', ('S',)), ('2003的GMT', ('S',)),
    ('查询海外5201服务器信息，并且告诉我他在哪个页签', ('A', 'S')),
    ('查国服2003服基础信息和GMT页签', ('A', 'S')),
])
def test_gmt_recall_keeps_required_modes_at_top_one(stateless, query, expected):
    index = CatalogModeIndex(stateless=stateless)
    result = index.build_folded_catalog(FULL, query, top_k=1)
    assert result.selected_modes == expected
    contracts = parse_call_contracts(result.catalog_text)
    assert contracts.contract_by_name('query-gmt-server-tab').risk == 'read'
    assert 'GMT 是游戏服管理后台' in result.catalog_text
    if expected == ('S',):
        assert index.build_folded_catalog(FULL, query, top_k=5).selected_modes == ('S',)


def test_passthrough_and_limit():
    index = CatalogModeIndex()
    short = FULL[:FULL.index('### 模式 F：')] + parse_catalog_sections(FULL).contracts_text
    for text, query, reason in [(short, '关服', 'below_threshold'), (FULL, '火星橙子', 'no_match'),
                                (FULL, '"()::*', 'no_match')]:
        result = index.build_folded_catalog(text, query)
        assert not result.folded and result.reason == reason and result.catalog_text == text
    assert index.build_folded_catalog(FULL, '合服', top_k=1).selected_modes == ('B', 'C', 'N', 'N2')
    assert len(index.build_folded_catalog(FULL, '状态 版本', top_k=1).selected_modes) == 1


def test_sqlite_unavailable(monkeypatch):
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('no such tokenizer: trigram')
    monkeypatch.setattr(sqlite3, 'connect', unavailable)
    index = CatalogModeIndex()
    assert 'G' in index.build_folded_catalog(FULL, 'supervisor').selected_modes
    assert 'B' in index.build_folded_catalog(FULL, '关服').selected_modes


def test_concurrent_text_only_search_and_atomic_rebuild():
    index = CatalogModeIndex()
    def search(n):
        key = 'shutdown' if n % 2 else 'basic_info.sh'
        text = FULL.replace(key, 'uniquephrase')
        result = index.build_folded_catalog(text, 'uniquephrase', top_k=1)
        assert result.selected_modes == (('B',) if n % 2 else ('A',))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(search, range(16)))
    cached = index._sections
    with pytest.raises(json.JSONDecodeError):
        index.build_folded_catalog(FULL.replace('"contracts":', 'bad:'), '关服')
    assert index._sections is cached
