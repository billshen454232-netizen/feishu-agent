"""按目录快照检索 Planner 模式。折叠结果只用于提示词。"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
import threading
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .muliu_plan import MuliuPlan

_MODE = re.compile(r'^### 模式 ([A-Z]+\d*)：([^\n]+)', re.M)
_BOUNDARY = re.compile(r'^(?:### 模式 |## )', re.M)
_BLOCK = re.compile(r'<!--\s*MULIU_CALL_CONTRACTS\s*(.*?)\s*MULIU_CALL_CONTRACTS\s*-->', re.S)
_PATH = re.compile(r'/home/serverGeneralScript/[\w./-]+', re.ASCII)
_EXTRA_PATHS = {'R': ('/home/serverGeneralScript/_bot/gvg_connection',)}
_SUMMARIES = {
    'E': '按指定赛季和剧本更新配置或调整正式开服时间',
    'R': '查询关联游戏服，按环境预检 GVG 启停',
}


@dataclass(frozen=True)
class CatalogModeSection:
    mode_id: str
    title: str
    text: str
    paths: tuple[str, ...]
    summary: str
    contracts: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class CatalogSections:
    preamble: str
    modes: tuple[CatalogModeSection, ...]
    contracts_json: dict[str, Any]
    contracts_text: str
    unassigned_contracts: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class FoldedCatalogResult:
    catalog_text: str
    folded: bool
    selected_modes: tuple[str, ...]
    total_modes: int
    original_chars: int
    folded_chars: int
    top_score: float
    reason: str
    hint_boosted_modes: tuple[str, ...] = ()


def parse_catalog_sections(full_catalog: str) -> CatalogSections:
    block = _BLOCK.search(full_catalog)
    markdown = full_catalog[:block.start()] if block else full_catalog
    data = json.loads(block[1]) if block else {'contracts': []}
    headings = list(_MODE.finditer(markdown))
    preamble = markdown[:headings[0].start()] if headings else markdown
    bodies = {}
    paths = {}
    owners: dict[str, set[str]] = {}
    for heading in headings:
        key = heading[1]
        end = _BOUNDARY.search(markdown, heading.end())
        body = markdown[heading.start():end.start() if end else None].rstrip()
        bodies[key] = body
        paths[key] = tuple(dict.fromkeys([*_PATH.findall(body), *_EXTRA_PATHS.get(key, ())]))
        for path in paths[key]:
            owners.setdefault(path, set()).add(key)

    # Ambiguous future references stay visible, just like unknown paths.
    assigned = {key: [] for key in bodies}
    unassigned = []
    for contract in data['contracts']:
        matches = owners.get(contract['path'], set())
        if len(matches) == 1:
            assigned[next(iter(matches))].append(contract)
        else:
            unassigned.append(contract)
    modes = []
    for heading in headings:
        key, title = heading.groups()
        body = bodies[key]
        purpose = re.search(r'\*\*用途\*\*：([^。\n]+)', body)
        summary = purpose[1].replace('**', '') if purpose else _SUMMARIES.get(key, '详见展开后的调用要求')
        modes.append(CatalogModeSection(key, title.strip(), body, paths[key], summary, tuple(assigned[key])))
    return CatalogSections(preamble, tuple(modes), data, block[0] if block else '', tuple(unassigned))


# One alias may deliberately recall several candidates for disambiguation.
_ALIASES = {
    'A': '查时 基础信息 状态 服信息 当前时间 剧本 版本 积分 账号',
    'B': '关服 停服 关闭 关掉 重启', 'C': '起服 启动 拉起 开服 重启',
    'D': '清服 清档 重置', 'E': '赛季 剧本 正式开服时间', 'F': '查时 debug 开服时间 starttime',
    'G': '起服失败 启动失败 日志', 'H': 'patch 补丁 热更', 'I': '版本 weekly dev qa',
    'J': '逻辑服 逻辑库', 'K': '战区 zone', 'L': '合服数据 合服记录',
    'M': '发布模式 gm面板 外部体验', 'N': '合服 并服 合到 合并到', 'N2': '合服工具 合服进程',
    'O': '阈值 热更 免重启 门槛 名额 hotfix', 'Q': '霸业 选服 开服配置检查',
    'R': 'gvg weekly dev qa 中心服 中心号 拓扑 关联服 overseas_devgvg nslg_gvgzonenum 连接配置 批量置nil 断开所有连接 强制重启', 'S': 'gmt 页签 在哪个页签 gmt页签 选服页签',
    'T': ('锁名额 开放剧本 赛季阶段 下赛季服务器 匹配期 战区赛季 下赛季匹配 阶段时长 结算阶段时长 '
          '锁名额预告期时长 结算预告期 本服组队期时长 跨服组队期时长 匹配期时长 公示期时长 关服时长'),
}
_CENTER = re.compile(r'中心[服号]\s*4(?!\d)|(?<!\d)(?:2022|2026|2028)(?!\d)')
_GMT_TAB_MENTION = re.compile(r'页签|(?<![a-z])gmt(?![a-z])', re.I)
_BASIC_INFO_MENTION = re.compile(r'基础信息|(?:服务器?|服)\s*(?:的\s*)?(?:信息|状态|开服信息)')
_GMT_TAB_CHANGE = re.compile(r'(?:修改|更改|切换|调整|更换|设置).{0,16}页签|页签.{0,8}(?:改|切换|调整|设为|换到)|(?:改|切换|调整|设为)(?:到|为|成)?\s*赛季')


_GMT_SEASON_MENTION = re.compile(
    r'锁名额|开放剧本|战区赛季|匹配期|下赛季.{0,12}(?:服|匹配)|战区.{0,24}赛季阶段|'
    r'阶段时长|结算预告期|(?:本服|跨服)组队期|公示期|关服期|关服时长'
)


def mentions_gmt_season(text: str) -> bool:
    return bool(_GMT_SEASON_MENTION.search(text))


def mentions_gmt_tab(text: str) -> bool:
    return bool(_GMT_TAB_MENTION.search(text)) and ("页签" in text or not mentions_gmt_season(text))


def requests_basic_info_and_gmt_tab(text: str) -> bool:
    """Recognize explicit combined reads, without treating a tab's attributes as basic info."""
    return (mentions_gmt_tab(text) and bool(_BASIC_INFO_MENTION.search(text))
            and not _GMT_TAB_CHANGE.search(text))


def _terms(query: str) -> tuple[str, ...]:
    # Use overlapping Chinese trigrams so an unsegmented sentence can match a phrase.
    terms = {}
    for token in re.findall(r'[a-z_]{3,}|[\u4e00-\u9fff]{3,}', query):
        if token.isascii():
            terms[token] = None
        else:
            for i in range(len(token) - 2):
                terms[token[i:i + 3]] = None
                if len(terms) >= 64:
                    break
        if len(terms) >= 64:
            break
    return tuple(terms)


def _build_fts(sections: CatalogSections) -> sqlite3.Connection | None:
    db = None
    try:
        db = sqlite3.connect(':memory:', check_same_thread=False)
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute("CREATE VIRTUAL TABLE modes USING fts5(mode_id UNINDEXED, body, tokenize='trigram')")
        db.executemany('INSERT INTO modes VALUES (?, ?)', ((m.mode_id, m.text) for m in sections.modes))
        db.commit()
        return db
    except sqlite3.Error:
        if db is not None:
            db.close()
        return None


def _scores(sections: CatalogSections, db: sqlite3.Connection | None, query: str) -> dict[str, float]:
    scores = {m.mode_id: 0.0 for m in sections.modes}
    terms = _terms(query)
    if db is not None and terms:
        match = ' OR '.join('"' + term.replace('"', '""') + '"' for term in terms)
        try:
            rows = db.execute('SELECT mode_id, bm25(modes) FROM modes WHERE modes MATCH ?', (match,))
            for key, rank in rows:
                # FTS5 returns negative BM25. Bound it below explicit alias votes.
                scores[key] = -rank / (1 - rank)
        except sqlite3.Error:
            db = None
    if db is None and terms:
        for mode in sections.modes:
            body = mode.text.lower()
            scores[mode.mode_id] = sum(term in body for term in terms) / len(terms)
    for key in scores:
        scores[key] += 2 * sum(alias in query for alias in _ALIASES.get(key, '').split())
    if _CENTER.search(query):
        for key in ('R', 'F'):
            if key in scores:
                scores[key] += 2
    return scores


def _select(scores: dict[str, float], query: str, top_k: int) -> set[str]:
    ranked = sorted((key for key in scores if scores[key]), key=scores.get, reverse=True)
    chosen = ranked[:max(1, min(6, top_k))]
    required = []
    if 'T' in scores and mentions_gmt_season(query):
        required.append('T')
    if requests_basic_info_and_gmt_tab(query):
        required.extend(('A', 'S'))
    elif 'S' in scores and mentions_gmt_tab(query) and not any(
        alias in query for key, aliases in _ALIASES.items() if key != 'S'
        for alias in aliases.split() if alias not in {'赛季', '剧本', '选服', 'weekly', 'dev', 'qa'}
    ):
        # Broad text overlap with assets or guide examples does not add a second action.
        return {'S'}
    if 'gvg' in query or '海外集群' in query:
        required.append('R')
        if any(word in query for word in ('时间', '几点', '查时', 'ctime')):
            required.extend(('A', 'F'))
    if 'N' in chosen:
        required.extend(('N', 'N2', 'B', 'C'))
    if 'R' in chosen and ('时间' in query or '开服' in query):
        required.extend(('R', 'F'))
    if 'D' in chosen and any(word in query for word in ('赛季', '剧本', '配置')):
        required.extend(('D', 'E'))
    if '重启' in query and ('B' in chosen or 'C' in chosen):
        required.extend(('B', 'C'))
    if '开服时间' in query or '当前时间' in query:
        required.extend(('A', 'E', 'F'))
    # Reserve room for linked modes before filling the remaining budget.
    return set(list(dict.fromkeys(key for key in required + chosen if key in scores))[:6])


def expand_modes(full_catalog: str, selected: tuple[str, ...], requested: tuple[str, ...]) -> str:
    """Rebuild one coherent contract block from the request's immutable catalog text."""
    sections = parse_catalog_sections(full_catalog)
    if not set(requested).issubset(m.mode_id for m in sections.modes):
        raise ValueError('未知模式')
    if not selected:  # Already using the full snapshot.
        return full_catalog
    return _render(sections, set(selected + requested)) or full_catalog


def _render(sections: CatalogSections, selected: set[str]) -> str | None:
    visible = [m for m in sections.modes if m.mode_id in selected]
    names = {c['name'] for m in visible for c in m.contracts}
    names.update(c['name'] for c in sections.unassigned_contracts)
    if not names:  # An empty contract array is invalid (e.g. disabled hotfix registry).
        return None
    contracts = [c for c in sections.contracts_json['contracts'] if c['name'] in names]
    data = dict(sections.contracts_json, contracts=contracts)
    overview = ['## 全部已登记模式总览（已按需展开相关模式）',
                '仅对已展开详细模式生成 operation。总览仅供识别能力，不可据此推断参数。']
    overview.extend(f'- 模式 {m.mode_id}：{m.title}。{m.summary}。' for m in sections.modes)
    block = '<!-- MULIU_CALL_CONTRACTS\n' + json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    return '\n\n'.join([sections.preamble.rstrip(), '\n'.join(overview), *(m.text for m in visible),
                        block + '\nMULIU_CALL_CONTRACTS -->'])


_CLOCK = r'\d{1,2}(?::\d{2}(?::\d{2})?|[点时](?:\d{1,2}分?)?)'
_TIME = re.compile(rf'(?<!\d)(?:\d{{4}}[-/年]\d{{1,2}}[-/月]\d{{1,2}}日?(?:[ t]*{_CLOCK})?|{_CLOCK}|\d{{10}})(?!\d)')
_REDACTED = re.compile(
    r'(?:(?:[a-z0-9_-]+|密码|口令|密钥|令牌|凭据|连接串|数据库连接)["\']?\s*[:=]\s*|bearer\s+)?\[已脱敏\]|'
    r'\[(?:敏感配置行已脱敏|数据库连接已脱敏|数据库主机|内部域名|内部主机|运行目录)\]|'
    r'(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)|'
    r'\b(?:sk-[a-z0-9_-]+|eyj[\w-]+\.[\w-]+\.[\w-]+)\b|(?:token|password|api[_-]?key|secret)\s+\S+'
)
_PLACEHOLDER = re.compile(r'<(?:NUM|TIME)>', re.I)


def _semantic_text(query: str) -> str:
    return ''.join(re.findall(r'[a-z\u4e00-\u9fff]+', _PLACEHOLDER.sub('', query)))


def _mask_ipv6(match: re.Match[str]) -> str:
    try:
        ipaddress.IPv6Address(match[0])
    except ValueError:  # Keep clocks such as 10:20:30 for time normalization.
        return match[0]
    return ' '


def normalize_recall_query(user_text: str) -> str:
    from .operation_message import mask_sensitive_operation_data

    text = mask_sensitive_operation_data(user_text).lower()
    text = re.sub(r'(?<![a-f0-9:])(?:[a-f0-9]{0,4}:){2,7}[a-f0-9]{0,4}(?![a-f0-9:])', _mask_ipv6, text)
    text = _REDACTED.sub(' ', text)
    text = _TIME.sub('<TIME>', text)
    text = re.sub(r'(?<!\d)\d{3,8}(?!\d)', '<NUM>', text)
    text = ' '.join(text.split())[:200].rstrip()
    return text if _semantic_text(text) else ''


class CatalogRecallHintStore:
    """Persist normalized recall evidence only. Never supply executable contracts."""

    def __init__(self, db_path: str | Path, *, max_active: int = 500) -> None:
        if str(db_path) != ':memory:':
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._max_active = max(0, max_active)
        db = self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=3000')
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
            CREATE TABLE IF NOT EXISTS recall_hints (
                id INTEGER PRIMARY KEY, normalized_query TEXT NOT NULL, target_modes_json TEXT NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                UNIQUE(normalized_query, target_modes_json));
            CREATE INDEX IF NOT EXISTS recall_hints_priority ON recall_hints(status, hit_count, updated_at);
        ''')
        try:
            self._init_fts()
            self._fts = True
        except sqlite3.Error:
            # A file previously used with FTS may still contain triggers on a lean SQLite build.
            db.rollback()
            for suffix in ('insert', 'update', 'delete'):
                db.execute(f'DROP TRIGGER IF EXISTS recall_hints_{suffix}')
            self._fts = False

    def _init_fts(self) -> None:
        self._db.executescript('''
            BEGIN IMMEDIATE;
            CREATE VIRTUAL TABLE IF NOT EXISTS recall_hints_fts USING fts5(normalized_query, tokenize='trigram');
            CREATE TRIGGER IF NOT EXISTS recall_hints_insert AFTER INSERT ON recall_hints
            WHEN new.status='active' BEGIN
                INSERT INTO recall_hints_fts(rowid,normalized_query) VALUES(new.id,new.normalized_query);
            END;
            CREATE TRIGGER IF NOT EXISTS recall_hints_update AFTER UPDATE OF status,normalized_query ON recall_hints
            WHEN old.status<>new.status OR old.normalized_query<>new.normalized_query BEGIN
                DELETE FROM recall_hints_fts WHERE rowid=old.id;
                INSERT INTO recall_hints_fts(rowid,normalized_query)
                    SELECT new.id,new.normalized_query WHERE new.status='active';
            END;
            CREATE TRIGGER IF NOT EXISTS recall_hints_delete AFTER DELETE ON recall_hints BEGIN
                DELETE FROM recall_hints_fts WHERE rowid=old.id;
            END;
            DELETE FROM recall_hints_fts;
            INSERT INTO recall_hints_fts(rowid,normalized_query)
                SELECT id,normalized_query FROM recall_hints WHERE status='active';
            COMMIT;
        ''')

    def record_hint(self, user_text: str, target_modes: Sequence[str]) -> bool:
        query = normalize_recall_query(user_text)
        modes = sorted({mode.strip() for mode in target_modes if mode.strip()})
        if not query or not modes:
            return False
        with self._lock, self._db as db:
            now = time.time_ns()
            db.execute('''INSERT INTO recall_hints(normalized_query,target_modes_json,created_at,updated_at)
                          VALUES(?,?,?,?) ON CONFLICT(normalized_query,target_modes_json) DO UPDATE SET
                          hit_count=hit_count+1,status='active',updated_at=excluded.updated_at''',
                       (query, json.dumps(modes), now, now))
            db.execute('''UPDATE recall_hints SET status='archived' WHERE id IN (
                          SELECT id FROM recall_hints WHERE status='active'
                          ORDER BY hit_count DESC,updated_at DESC,id DESC LIMIT -1 OFFSET ?)''', (self._max_active,))
        return True

    def archive_hint(self, hint_id: int) -> bool:
        with self._lock, self._db as db:
            return db.execute("UPDATE recall_hints SET status='archived',updated_at=? WHERE id=? AND status='active'",
                              (time.time_ns(), hint_id)).rowcount == 1

    def list_hints(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute('SELECT * FROM recall_hints ORDER BY updated_at DESC,id DESC LIMIT ?',
                                    (max(0, limit),))
            return [dict(row, target_modes=json.loads(row['target_modes_json'])) for row in rows]

    def _candidates(self, query: str) -> list[sqlite3.Row]:
        active = "SELECT *,0 AS rank FROM recall_hints WHERE status='active'"
        exact = self._db.execute(active + ' AND normalized_query=?', (query,)).fetchall()
        if exact:
            return exact
        terms = _terms(_PLACEHOLDER.sub(' ', query))
        if self._fts and terms:
            try:
                match = ' OR '.join(f'"{term}"' for term in terms)
                return self._db.execute('''SELECT h.*,bm25(recall_hints_fts) AS rank FROM recall_hints_fts
                    JOIN recall_hints h ON h.id=recall_hints_fts.rowid
                    WHERE recall_hints_fts MATCH ? AND h.status='active' ORDER BY rank LIMIT 50''', (match,)).fetchall()
            except sqlite3.Error:
                self._fts = False
        return self._db.execute(active).fetchall()

    def boost_modes(self, user_text: str, valid_modes: Collection[str], *, limit: int = 5) -> dict[str, float]:
        query = normalize_recall_query(user_text)
        if not query or not valid_modes or limit <= 0:
            return {}
        with self._lock:
            rows = self._candidates(query)
        semantic = _semantic_text(query)
        scores: dict[str, float] = {}
        for row in rows:
            candidate = row['normalized_query']
            if query == candidate:
                score = 11.0
            else:
                other = _semantic_text(candidate)
                similarity = SequenceMatcher(None, semantic, other, autojunk=False).ratio()
                if min(len(semantic), len(other)) < 3 or similarity < 0.85:
                    continue
                score = 8 + similarity - row['rank'] / (1 - row['rank'])
            score += min(1.0, (row['hit_count'] - 1) * 0.1)
            for mode in json.loads(row['target_modes_json']):
                if mode in valid_modes:
                    scores[mode] = min(12.0, scores.get(mode, 0.0) + score)
        return dict(sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:limit])


class CatalogModeIndex:
    """Keep the most recent snapshot. Never use a connection outside its lock."""

    def __init__(self, *, stateless: bool = False) -> None:
        self._stateless = stateless
        self._lock = threading.RLock()
        self._digest = ''
        self._connection: sqlite3.Connection | None = None
        self._sections: CatalogSections | None = None

    def _snapshot(self, full_catalog: str) -> CatalogSections:
        digest = hashlib.sha256(full_catalog.encode()).hexdigest()
        with self._lock:
            if digest != self._digest or self._sections is None:
                sections = parse_catalog_sections(full_catalog)
                db = _build_fts(sections)
                old = self._connection
                self._digest, self._sections, self._connection = digest, sections, db
                if old is not None:
                    old.close()
            return self._sections

    def valid_modes(self, full_catalog: str) -> tuple[str, ...]:
        return tuple(m.mode_id for m in self._snapshot(full_catalog).modes if m.contracts)

    def resolve_plan_modes(self, full_catalog: str, plan: MuliuPlan) -> tuple[str, ...]:
        owners = {c['path']: m.mode_id for m in self._snapshot(full_catalog).modes for c in m.contracts}
        return tuple(dict.fromkeys(owners[s.path] for s in plan.steps if s.path in owners))

    def build_folded_catalog(self, full_catalog: str, user_text: str, *, top_k: int = 5,
                             min_modes_to_fold: int = 6,
                             hint_boosts: Mapping[str, float] | None = None) -> FoldedCatalogResult:
        query = user_text.lower()
        size = len(full_catalog)
        if self._stateless:
            sections = parse_catalog_sections(full_catalog)
            scores = _scores(sections, None, query) if len(sections.modes) >= min_modes_to_fold else {}
        else:
            with self._lock:
                sections = self._snapshot(full_catalog)
                scores = (_scores(sections, self._connection, query)
                          if len(sections.modes) >= min_modes_to_fold else {})
        total = len(sections.modes)
        if total < min_modes_to_fold:
            return FoldedCatalogResult(full_catalog, False, (), total, size, size, 0, 'below_threshold')
        boosts = hint_boosts or {}
        boosted = tuple(key for key in scores if boosts.get(key, 0) > 0)
        for key in boosted:
            scores[key] += boosts[key]
        top = max(scores.values(), default=0)
        if not top:
            return FoldedCatalogResult(full_catalog, False, (), total, size, size, 0, 'no_match')
        selected = _select(scores, query, top_k)
        text = _render(sections, selected)
        if text is None:
            return FoldedCatalogResult(full_catalog, False, (), total, size, size, top, 'no_contracts')
        ids = tuple(m.mode_id for m in sections.modes if m.mode_id in selected)
        return FoldedCatalogResult(text, True, ids, total, size, len(text), top, 'folded', boosted)
