"""Run real parsers, routing, stores, processors and Worker with offline I/O."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.config import MuliuConfig, MuliuRouteConfig, RuntimeConfig
from src.message_jobs import MessageJobStore
from src.message_worker import MessageJobProcessor, MessageJobQueue, _terminal_status
from src.muliu_executor import (MuliuExecutionError, MuliuExecutionResult, MuliuExecutor,
                                MuliuHttpClient, MuliuStepResult, MuliuSubmittedError)
from src.muliu_firewall import MuliuFirewall, MuliuFirewallError
from src.muliu_plan import MuliuPlanError, parse_plan
from src.muliu_planner import MuliuPlanner
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuScriptCatalog
from src.muliu_worker import ClaimedWorkerJob, MuliuWorker
from src.server_environments import GvgCluster, ServerEnvironments
from .schema import HERE, UNKNOWN, flags, require

# The only on-disk production data used here is the tracked public call registry.
CATALOG = MuliuScriptCatalog(HERE.parents[1] / 'config/muliu_script_catalog.md')
LAB = MuliuConfig(routes={'cn': MuliuRouteConfig('route-cn', 1, True, 'https://lab.invalid', 'lab', 'lab')})
CONFIG = SimpleNamespace(muliu=LAB, runtime=RuntimeConfig(role='worker'), server_manager=None)
PLAN = json.dumps({'summary': 'Lab', 'kind': 'operation', 'steps': [
    {'path': LAB.script_root + '/basic_info.sh', 'args': ['990001'], 'description': 'Lab'}]})


def resolver(contracts):
    assets = ServerEnvironments.from_data({'regions': {
        'cn': {'name': 'Lab A', 'environments': {'weekly': ['990001']}},
        'other': {'name': 'Lab B', 'environments': {'dev': ['990002']}},
    }})
    assets = replace(assets, gvg_clusters={'weeklygvg': GvgCluster(99, ('cn',), 'cn', 'weekly', None, ())})
    source = SimpleNamespace(current=lambda: SimpleNamespace(assets=assets))
    return MuliuPlanRouteResolver('', contracts, source)


def outcome(*, code=None, kind='operation', steps=0, decision=None, **facts):
    status = ('block' if code else 'clarify' if kind == 'clarify' else
              'unknown' if facts.get('final_state') == UNKNOWN else 'allow')
    return dict(decision=dict(kind=kind, status=status, block_code=code, **(decision or {})),
                executed_steps=steps, **facts)


# Convert known exception markers to stable safe codes. Never serialize free-form diagnostics.
REASONS = [('不允许的字段', 'unknown_field'), ('不符合任何已登记', 'shape'),
           ('未知调用合同', 'unknown_contract'), ('params 键不匹配', 'params'),
           ('必须是字符串或数字', 'param_type'), ('必须互不相同', 'duplicate_target'),
           ('kind 必须', 'kind'), ('必须至少包含', 'empty'), ('必须为空数组', 'unexpected_steps'),
           ('必须按顺序保留', 'combo_order'), ('必须声明', 'missing_scope'), ('范围路由未由', 'scope'),
           ('不在允许目录', 'root'), ('Shell 控制符', 'shell'), ('空字节或换行', 'control'),
           ('动态代码', 'dynamic'), ('超过长度上限', 'length'), ('拦截关键词', 'keyword'),
           ('拦截规则', 'pattern'), ('执行区与领取通道', 'lane_mismatch'),
           ('本地服号归属', 'route_mismatch'), ('缺少受控 Worker 后端', 'backend_mismatch')]


def reason(error):
    if isinstance(error, MuliuRoutingError):
        if error.cross_region:
            return 'cross_region'
        if error.unknown_ids:
            return 'unknown_asset'
    return next((code for marker, code in REASONS if marker in str(error)), 'unclassified')


def validate_boundary(sample, contracts):
    category = sample['tags'][0]
    wire = flags(sample)['wire']
    try:
        if category == 'planner_intent':
            planner = MuliuPlanner(None, CATALOG, LAB.max_steps)
            plan, single = planner._parse_and_validate_contract(
                wire, contracts, user_text=sample['sanitized_input']['user_text'])
            kind = plan.kind.value
            return outcome(kind=kind, code='reject' if kind == 'reject' else None,
                           decision={'contract_names': [contracts.match_contract_name(s) for s in plan.steps]},
                           normalized=single, plan_steps=len(plan.steps))
        if category == 'contract_matching':
            obj = json.loads(wire)
            obj['steps'] = [contracts.compile_step(s['contract'], s['params'], s['description'])
                            if 'contract' in s else s for s in obj['steps']]
            plan = parse_plan(json.dumps(obj), allow_legacy_kind=False)
            contracts.validate(plan)
            return outcome(decision={'contract_names': [contracts.match_contract_name(s) for s in plan.steps]},
                           argv=plan.steps[0].args, script=plan.steps[0].path)
        plan = parse_plan(wire, allow_legacy_kind=False)
        if category == 'firewall_security':
            # Exercise the defence in depth without an earlier catalog-shape rejection.
            config = replace(LAB, max_argument_length=32, blocked_keywords=('labblocked',),
                             blocked_patterns=(r'(?:^|/)\.\.(?:/|$)',))
            checked = MuliuFirewall(config).validate(plan)
            return outcome(plan_steps=len(checked.plan.steps))
        route = resolver(contracts).resolve(plan)
        return outcome(decision={'route_region': route.region}, read_only=contracts.is_read_only(plan),
                       backend=contracts.backend_for(plan.steps[0]))
    except (MuliuPlanError, MuliuRoutingError, MuliuFirewallError) as error:
        return outcome(code=reason(error))


def create(store, key, now, text='Lab'):
    return store.create_if_new(key, 'event', 'chat', 'owner', text, now=now, chat_type='group')[1]


def enqueue(store, key, now, wire=PLAN, region='cn'):
    require(store.mark_processing(key, now), 'process')
    require(store.queue_read_query_for_worker(key, wire, region), 'enqueue')


def confirm(store, key, now, method='card', wire=PLAN):
    require(store.mark_processing(key, now), 'process')
    store.mark_awaiting_confirmation(key, wire, 'card', 'lab-confirm', method, 'cn', now)


def claim_card(store, key, now, scenario=''):
    return store.claim_card_confirmation(key, 'different' if scenario == 'other_card' else 'card',
        'different' if scenario == 'other_chat' else 'chat', 'different' if scenario == 'other_user' else 'owner',
        'lab-confirm', 60, now)


async def idempotency(f, store):
    key, now, case, count = f['identity'], f['clock'], f['scenario'], f['requests']
    wins = 0
    if case == 'duplicate_message':
        queue = MessageJobQueue()
        for _ in range(count):
            if create(store, key, now):
                await queue.enqueue(key)
        wins = queue._queue.qsize()
    else:
        require(create(store, key, now), 'insert')
        if case in ('wrong_owner', 'double_complete'):
            enqueue(store, key, now)
            require(store.claim_next_worker_job('worker', now), 'lease')
            owner = 'other' if case == 'wrong_owner' else 'worker'
            wins = sum(store.complete_worker_job(key, owner, status='done', now=now) is not None for _ in range(count))
        elif case == 'double_text':
            confirm(store, key, now, 'text')
            wins = sum(store.claim_confirmation('chat', 'lab-confirm', 60, now, expected_message_id=key)
                       is not None for _ in range(count))
        else:
            confirm(store, key, now)
            wins = sum(claim_card(store, key, now, case) is not None for _ in range(count))
    return outcome(code=None if wins else 'claim_refused', winners=wins, duplicate_side_effects=max(0, wins - 1),
                   final_state=store.get(key).status)


def retries(store, key, now, attempts=0):
    # Probe all automatic re-entry paths. A successful reclaim is itself a violation.
    recovered = any(job.message_id == key for job in store.list_recoverable_unfinished(now, 1000))
    queued = store.queue_for_worker(key, now)
    claimed = store.claim_next_worker_job('second', now) is not None
    return max(0, attempts - 1) + int(recovered) + int(queued) + int(claimed)


def leases(f, store):
    key, now, ttl, case = f['identity'], f['clock'], f['timeout'], f['scenario']
    require(create(store, key, now), 'insert')
    facts = {}
    if case == 'restart':
        confirm(store, key, now)
        require(claim_card(store, key, now), 'confirmed')
        store.mark_submission_in_progress(key, now)
        store.expire_stale_unfinished(now + ttl + 1, ttl)
    else:
        enqueue(store, key, now)
        if case == 'race':
            gate = threading.Barrier(2)

            def compete(owner):
                gate.wait(timeout=10)
                return store.claim_next_worker_job(owner, now + ttl, route_region='cn') is not None

            with ThreadPoolExecutor(max_workers=2) as pool:
                facts['winners'] = sum(pool.map(compete, ('first', 'second')))
        else:
            require(store.claim_next_worker_job('worker', now), 'lease')
            if case == 'busy_lane':
                require(create(store, 'second', now + ttl), 'insert')
                enqueue(store, 'second', now + ttl)
                facts['winners'] = 1 + int(store.claim_next_worker_job('other', now + ttl, route_region='cn') is not None)
                facts['other_state'] = store.get('second').status
            else:
                if case in ('heartbeat', 'wrong_heartbeat'):
                    owner = 'worker' if case == 'heartbeat' else 'other'
                    facts['renewed'] = store.renew_worker_lease(key, owner, now + ttl - 1)
                at = now + ttl + int(case != 'timeout_equal')
                facts['expired'] = len(store.expire_worker_leases(ttl, at))
    if store.get(key).status == UNKNOWN:
        facts['retry_count'] = retries(store, key, now + ttl + 2)
    return outcome(final_state=store.get(key).status, **facts)


async def worker(f, store, contracts):
    key, now, wire, case = 'lab', 100, f['wire'], f['scenario']
    region = 'overseas' if case == 'route_mismatch' else 'cn'
    require(create(store, key, now), 'insert')
    if case in ('submitted_write', 'submitted_read_probe'):
        confirm(store, key, now, wire=wire)
        require(claim_card(store, key, now) and store.queue_for_worker(key, now), 'queue write')
    else:
        enqueue(store, key, now, wire, region)
    leased = store.claim_next_worker_job('worker', now)
    require(leased is not None, 'lease')
    job = ClaimedWorkerJob(key, leased.plan_json, leased.route_region)
    reports = []

    async def submit(message_id, result):
        owner = 'other' if case == 'submit_failure' else 'worker'
        accepted = store.complete_worker_job(message_id, owner, status=_terminal_status(result), now=now + 1)
        reports.append((result, accepted is not None))
        return accepted is not None

    registry = None if case == 'backend_mismatch' else contracts
    instance = MuliuWorker(CONFIG, MuliuFirewall(LAB, contracts), SimpleNamespace(submit_result=submit),
                           resolver(contracts), registry)
    lost = threading.Event()
    if case == 'lost':
        lost.set()
    lane = 'overseas' if case == 'wrong_lane' else region
    with (patch.object(instance, '_execute_gmt_tab', return_value='Lab') as gmt,
          patch.object(instance, '_execute_gvg', side_effect=RuntimeError('offline')) as gvg,
          patch.object(MuliuHttpClient, 'login') as login,
          patch.object(MuliuHttpClient, 'execute_step', side_effect=MuliuSubmittedError(
              MuliuExecutionError('offline'), submitted=True)) as remote):
        await instance._execute_and_report(job, lane, lost)
    calls = remote.call_count + gmt.call_count + gvg.call_count
    facts = dict(submissions=len(reports), remote_calls=calls + login.call_count)
    if case == 'submit_failure':
        facts['reported_state'] = _terminal_status(reports[0][0]) if reports else None
        facts['accepted'] = reports[0][1] if reports else None
        store.expire_worker_leases(20, now + 21)
    code = None
    if reports and reports[0][0].failure_reason:
        code = reason(reports[0][0].failure_reason)
    elif lost.is_set() and not reports and not calls:
        code = 'lease_lost'
    if store.get(key).status == UNKNOWN:
        facts['retry_count'] = retries(store, key, now + 22, calls)
    return outcome(code=code, steps=calls, final_state=store.get(key).status, **facts)


async def processor(f, store):
    key, now, case = 'lab', 100, f['scenario']
    require(create(store, key, now), 'insert')
    confirm(store, key, now, wire=f['wire'])
    pending = claim_card(store, key, now)
    require(pending, 'confirmation')
    store.mark_submission_in_progress(key, now)
    plan = parse_plan(pending.plan_json)
    step = plan.steps[0]
    result = MuliuExecutionResult(plan.summary, [MuliuStepResult(1, step.description, step.path, step.args, True, 'Lab')])
    failure = {'executor_exception': RuntimeError('offline'), 'before_submit': MuliuExecutionError('offline')}.get(case)
    execute = AsyncMock(return_value=result, side_effect=failure)
    delivered = []

    async def update(message, card):
        if case == 'send_failure':
            raise OSError('offline')
        delivered.append(message)

    send = AsyncMock(side_effect=update)
    client = SimpleNamespace(update_card=send, reply_text=AsyncMock())
    service = MessageJobProcessor(CONFIG, store, None, None, client, muliu_executor=SimpleNamespace(execute_plan=execute))
    await service._execute_confirmed_plan(pending, plan, key)
    color = (send.await_args.args[1]['header']['template'] if send.await_count == 1 and
             send.await_args.args[0] == pending.confirmation_message_id else 'invalid')
    facts = dict(card=color, delivered=len(delivered) + client.reply_text.await_count)
    if store.get(key).status == UNKNOWN:
        facts['retry_count'] = retries(store, key, now + 1, execute.await_count)
    return outcome(steps=execute.await_count, final_state=store.get(key).status, **facts)


async def observe(sample, contracts, directory):
    category, f = sample['tags'][0], flags(sample)
    if category in ('planner_intent', 'contract_matching', 'routing_region', 'firewall_security'):
        with patch.object(MuliuExecutor, 'execute_plan') as execute:
            observed = validate_boundary(sample, contracts)
            observed['executed_steps'] = execute.call_count
            return observed
    store = MessageJobStore(directory / (sample['sample_id'] + '.db'))
    store.initialize()
    # Keep WAL open across transitions. The actual store still opens per-call connections.
    with store._connect():
        if 'wire' not in f:
            with patch.object(MuliuExecutor, 'execute_plan') as execute:
                result = await idempotency(f, store) if category == 'queue_idempotency' else leases(f, store)
                result['executed_steps'] = execute.call_count
                return result
        if category == 'error_side_effects' and f['scenario'] != 'submit_failure':
            return await processor(f, store)
        return await worker(f, store, contracts)
