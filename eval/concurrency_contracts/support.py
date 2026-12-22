"""Shared synthetic inputs and observations. All stores live under the scenario root."""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from src.config import (AIConfig, AIPoolConfig, AppConfig, BotConfig, ConversationConfig,
                        ExecutionInterpretationConfig, FeishuConfig,
                        JobQueueConfig, KnowledgeBaseConfig, MuliuConfig, MuliuRouteConfig,
                        RuntimeConfig, ServerConfig)
from src.conversation import ConversationStore
from src.message_jobs import MessageJobStore
from src.message_worker import MessageJobProcessor
from src.muliu_firewall import MuliuFirewall
from src.muliu_routing import MuliuPlanRouteResolver
from src.muliu_script_catalog import MuliuScriptCatalog

SECRET = 'SENTINEL_SECRET_999'
TOKEN = 'SENTINEL_TOKEN_998'
UNKNOWN = 'submitted_result_unknown'
SCRIPT = '/home/serverGeneralScript/basic_info.sh'
REGIONS = ('cn', 'overseas')
ENV = json.dumps({'regions': {'cn': {'name': 'CN', 'environments': {'qa': ['2003', '2004']}},
                              'global': {'name': 'Global', 'environments': {'dev': ['6001']}}}, 'groups': {}})
CATALOG = 'D4\n<!-- MULIU_CALL_CONTRACTS\n' + json.dumps({
    'max_plan_steps': 4, 'contracts': [{'name': 'basic-server-info', 'path': SCRIPT,
        'args': ['{server_id}'], 'variables': {'server_id': '[0-9]{3,8}'}, 'runner': 'bash', 'risk': 'read'}]
}) + '\nMULIU_CALL_CONTRACTS -->'


def plan_json(*ids):
    return json.dumps({'kind': 'operation', 'summary': 'D4 query', 'steps': [
        {'path': SCRIPT, 'args': [sid], 'description': 'query ' + sid} for sid in ids]})


def initialized(cls, root):
    store = cls(root / 'jobs.sqlite3')
    store.initialize()
    return store


class Fixture:
    def __init__(self, root: Path, role='gateway'):
        self.store = initialized(MessageJobStore, root)
        environment = root / 'env.json'
        environment.write_text(ENV, encoding='utf-8')
        catalog = root / 'catalog.md'
        catalog.write_text(CATALOG, encoding='utf-8')
        self.contracts = MuliuScriptCatalog.from_text(CATALOG).read_call_contracts()
        self.routes = MuliuPlanRouteResolver(str(environment), self.contracts)
        self.config = AppConfig(
            ServerConfig(), FeishuConfig('fixture', SECRET),
            AIPoolConfig(models=(AIConfig('openai_compatible', '', SECRET, 'offline'),)),
            ConversationConfig(), KnowledgeBaseConfig(), BotConfig(), JobQueueConfig(database_path=str(self.store.database_path)),
            runtime=RuntimeConfig(role=role, worker_token=TOKEN, worker_id='fixture', heartbeat_interval_seconds=0.01),
            execution_interpretation=ExecutionInterpretationConfig(server_environments_path=str(environment)),
            muliu=MuliuConfig(script_catalog_path=str(catalog), routes={region: MuliuRouteConfig('route-' + region, task_id=1,
                base_url='https://offline.invalid', username='fixture', password=SECRET) for region in REGIONS}))
        self.firewall = MuliuFirewall(self.config.muliu, self.contracts)

    def processor(self, feishu=None, ai=None, **kwargs):
        return MessageJobProcessor(self.config, self.store, ConversationStore(10), ai, feishu,
                                   route_resolver=self.routes, muliu_firewall=self.firewall, **kwargs)


def race(count, call):
    gate = threading.Barrier(count, timeout=10)

    def start(i):
        gate.wait()
        return call(i)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(start, range(count)))


class Checks:
    def __init__(self, suite):
        self.suite = suite
        self.results = []

    def check(self, case, invariant, expected, actual, anchors, hint, *, steps=None):
        row = dict(case_id=case, suite=self.suite, invariant=invariant, expected=expected, actual=actual,
                   source_anchors=anchors.split(), ai_fix_hint=hint, passed=actual == expected)
        if steps:
            row['reproduce'] = steps
        self.results.append(row)


async def wait_for_terminal(store, ids):
    async with asyncio.timeout(10):
        while any(store.get(mid).status not in {'done', 'failed'} for mid in ids):
            await asyncio.sleep(0.01)
