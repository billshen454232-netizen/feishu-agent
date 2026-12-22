"""Races coordinated by barriers/events rather than scheduler delays."""
import asyncio
import json
from collections import Counter
import threading
import time
from unittest.mock import patch

from src.message_worker import MessageJobQueue
from src.muliu_executor import MuliuHttpClient
from src.muliu_worker import ClaimedWorkerJob, MuliuWorker
from .support import ENV, Fixture, REGIONS, UNKNOWN, plan_json, race, wait_for_terminal

SUCCESS = 'AI_OP_END status=success\nEND'
CLAIM = 'src/message_jobs.py:244-329 src/muliu_worker.py:345-363'
CONFIRM = 'src/message_jobs.py:453-509 src/message_worker.py:442-509'
LOSS = 'src/muliu_worker.py:449-453 src/muliu_worker.py:664-675 src/muliu_executor.py:477-478'
EXPIRY = 'src/message_jobs.py:304-380 src/app.py:921-958'
LANE = 'src/message_worker.py:197-223 src/message_worker.py:1910-1988'


def queue_query(store, mid, region, *ids):
    store.create_if_new(mid, mid, 'chat', 'user', 'query')
    store.mark_processing(mid)
    if not store.queue_read_query_for_worker(mid, plan_json(*ids), region):
        raise RuntimeError('query setup failed')


def worker(f, gateway):
    return MuliuWorker(f.config, f.firewall, gateway, f.routes, f.contracts)


class Gateway:
    """Public Worker protocol backed by a real job database."""
    def __init__(self, store, owner, barrier=None):
        self.store, self.owner, self.barrier = store, owner, barrier
        self.claim = None
        self.reports = []

    async def claim_next_job(self, route_region):
        def claim():
            if self.barrier:
                self.barrier.wait()
            return self.store.claim_next_worker_job(self.owner, route_region=route_region, now=100)
        self.claim = await asyncio.to_thread(claim)
        if self.claim:
            return ClaimedWorkerJob(self.claim.message_id, self.claim.plan_json, self.claim.route_region)

    async def heartbeat(self, message_id):
        return self.store.renew_worker_lease(message_id, self.owner, now=100)

    async def submit_result(self, message_id, result):
        self.reports.append(message_id)
        status = 'done' if result.succeeded else UNKNOWN if result.result_unknown else 'failed'
        return self.store.complete_worker_job(message_id, self.owner, status=status) is not None


async def dual_region_lease_race(root, checks):
    f = Fixture(root, 'worker')
    store = f.store
    regions = REGIONS * 4
    # Distinct target identifiers allow execution counts independent of the claim ledger.
    env = json.loads(ENV)
    ids = {r: [str(start + n) for n in range(4)] for r, start in zip(REGIONS, (2003, 6001))}
    env['regions']['cn']['environments']['qa'] = ids['cn']
    env['regions']['global']['environments']['dev'] = ids['overseas']
    (root / 'env.json').write_text(json.dumps(env), encoding='utf-8')
    expected = {mid: r for r in REGIONS for mid in ids[r]}
    for mid, region in expected.items():
        queue_query(store, mid, region, mid)
    claims, executed, reported, mismatches, waves = [], [], [], [], []
    for _ in range(4):
        gate = threading.Barrier(len(regions), timeout=10)
        clients = [Gateway(store, f'w{i}', gate) for i in range(len(regions))]
        release = threading.Event()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        before = len(executed)

        def execute(step):
            executed.append(step.args[0])
            if len(executed) >= before + 2:
                loop.call_soon_threadsafe(started.set)
            if not release.wait(12):
                raise TimeoutError
            return SUCCESS

        with patch.object(MuliuHttpClient, 'login', return_value=None), patch.object(
                MuliuHttpClient, 'execute_step', side_effect=execute):
            tasks = [asyncio.create_task(worker(f, gw).run_once(r)) for gw, r in zip(clients, regions)]
            try:
                async with asyncio.timeout(10):
                    while not started.is_set() and not all(t.done() for t in tasks):
                        await asyncio.sleep(0.005)
                    # Keep both owners live until every contender has received its claim decision.
                    while any(not t.done() and not gw.claim for t, gw in zip(tasks, clients)):
                        await asyncio.sleep(0.005)
                leased = Counter(expected[mid] for mid in expected if store.get(mid).status == 'leased')
                waves.append([leased[r] for r in REGIONS])
            finally:
                release.set()
                await asyncio.gather(*tasks)
        for gw, r in zip(clients, regions):
            if gw.claim:
                job = gw.claim
                claims.append(job.message_id)
                if job.route_region != r or expected.get(job.message_id) != r or job.worker_id != gw.owner:
                    mismatches.append(job.message_id)
            reported.extend(gw.reports)
    checks.check('dual_region_lease_race', 'each region holds one live lease while both execute',
                 [[1, 1]] * 4, waves, CLAIM, 'Enforce one owner per region, allow independent regions.')
    checks.check('region-owner', 'each lease matches requested region and owner', [], sorted(mismatches),
                 CLAIM, 'Check job region and owner before dispatch.')
    for name, ledger in [('claims', claims), ('executions', executed), ('reports', reported),
                         ('done', [mid for mid in expected if store.get(mid).status == 'done'])]:
        checks.check('region-' + name, 'one per target: ' + name, sorted(expected), sorted(ledger), CLAIM,
                     'Trace the first differing target through claim, execution and completion.')


async def idempotency_and_confirm_race(root, checks):
    f = Fixture(root)
    store = f.store
    created = race(8, lambda i: store.create_if_new('request', f'e{i}', 'chat', 'user', 'query', chat_type='group'))
    checks.check('idempotency_and_confirm_race', 'one durable request across duplicate events', [1, 1],
                 [sum(new for _, new in created), len({j.event_id for j, _ in created})],
                 'src/message_jobs.py:132-165', 'Deduplicate by message_id and return the original event.')
    store.create_if_new('expired', 'old', 'chat', 'user', 'query', now=1, chat_type='group')
    for mid in ('request', 'expired'):
        store.mark_awaiting_confirmation(mid, plan_json('2003'), 'card-' + mid, 'ABC123', 'card', 'cn',
                                         now=1 if mid == 'expired' else None)

    def click(mid='request', user='user'):
        async def submit():
            processor = f.processor()
            try:
                return await processor.process_card_action(action='confirm_operation', request_message_id=mid,
                    confirmation_message_id='card-' + mid, chat_id='chat', user_id=user,
                    confirmation_token='ABC123') is not None
            finally:
                await processor.stop()
        return asyncio.run(submit())

    denied = race(6, lambda i: click(user='other') if i % 2 else click('expired'))
    checks.check('confirm-denied', 'foreign or expired cards cause zero submissions', [0, True, True, True],
        [sum(denied), store.get('request').status == 'awaiting_confirmation',
         store.get('expired').status == 'awaiting_confirmation', store.claim_next_worker_job('observer') is None],
        CONFIRM, 'Validate requester and expiry before consuming a card.')
    clicks = race(8, lambda i: click() if i < 6 else click(user='other'))
    checks.check('confirm-winner', 'only one legitimate concurrent winner', [1, 0],
                 [sum(clicks[:6]), sum(clicks[6:])], CONFIRM, 'Atomically consume only the matching pending card.')
    gw = Gateway(store, 'owner')
    wf = Fixture(root, 'worker')
    with patch.object(MuliuHttpClient, 'login', return_value=None), patch.object(
            MuliuHttpClient, 'execute_step', return_value=SUCCESS) as execute:
        await worker(wf, gw).run_once('cn')
        replayed = race(4, lambda i: click())
        await worker(wf, gw).run_once('cn')
    checks.check('confirm-once', 'one execution and no consumed-card replay', [1, ['request'], 0, 'done', True],
        [execute.call_count, gw.reports, sum(replayed), store.get('request').status,
         store.claim_next_worker_job('observer') is None], CONFIRM, 'Prevent replay after confirmation or completion.')


async def lease_loss_expiry_and_late_report(root, checks):
    f = Fixture(root, 'worker')
    store = f.store
    queue_query(store, 'control', 'cn', '2003', '2004')
    control = Gateway(store, 'active')
    with patch.object(MuliuHttpClient, 'login', return_value=None), patch.object(
            MuliuHttpClient, 'execute_step', return_value=SUCCESS) as healthy:
        await worker(f, control).run_once('cn')
    checks.check('lease-control', 'valid owner completes both steps before lease-loss comparison',
        [2, 'done'], [healthy.call_count, store.get('control').status], CLAIM,
        'Check the two-step plan and normal completion path before diagnosing lease loss.')
    queue_query(store, 'old', 'cn', '2003', '2004')
    started, release = threading.Event(), threading.Event()
    refused = []
    calls = []

    class ExpiringGateway(Gateway):
        async def heartbeat(self, message_id):
            if not started.is_set():
                return await super().heartbeat(message_id)
            store.expire_worker_leases(30, now=131)
            renewed = store.renew_worker_lease(message_id, self.owner, now=132)
            refused.append(not renewed)
            asyncio.get_running_loop().call_soon(release.set)
            return renewed

    def execute(step):
        calls.append(step.args[0])
        started.set()
        if not release.wait(5):
            raise TimeoutError
        return SUCCESS

    gw = ExpiringGateway(store, 'old-worker')
    with patch.object(MuliuHttpClient, 'login', return_value=None), patch.object(
            MuliuHttpClient, 'execute_step', side_effect=execute):
        await worker(f, gw).run_once('cn')
    checks.check('lease_loss_expiry_and_late_report', 'rejected heartbeat stops next step and report',
                 [True, ['2003'], []], [bool(refused) and all(refused), calls, gw.reports], LOSS,
                 'Stop starting steps and suppress result submission on lease rejection.')
    checks.check('expired-no-reclaim', 'unknown is terminal and cannot be reclaimed', [UNKNOWN, 0, 0],
        [store.get('old').status, len(store.expire_worker_leases(30, now=170)),
         sum(x is not None for x in race(6, lambda i: store.claim_next_worker_job(str(i))))],
        EXPIRY, 'Exclude expired submissions from all future claims.')
    before = store.get('old')
    queue_query(store, 'new', 'cn', '2003')
    store.claim_next_worker_job('new-worker', route_region='cn')
    late = race(6, lambda i: store.complete_worker_job('old' if i % 2 else 'new', 'old-worker', status='done'))
    current = store.get('new')
    checks.check('late-report', 'late and wrong-owner reports rejected without changing either job',
        [0, UNKNOWN, True, 'leased', 'new-worker', True, 'done'],
        [sum(x is not None for x in late), store.get('old').status, store.get('old').last_error == before.last_error,
         current.status, current.worker_id,
         store.complete_worker_job('new', 'new-worker', status='done') is not None, store.get('new').status],
        EXPIRY, 'Require an active lease and the same worker for every result.')


async def lane_fairness_isolation_and_drain(root, checks):
    f = Fixture(root, 'local')
    queue = MessageJobQueue()
    started, release = asyncio.Event(), asyncio.Event()
    calls, replies, overlaps = [], [], []
    busy = set()

    class Chat:
        async def generate(self, history, text):
            if text[0] in busy:
                overlaps.append(text)
            busy.add(text[0])
            calls.append(text)
            try:
                if text in ('a0', 'd0'):
                    started.set()
                    await release.wait()
                await asyncio.sleep(0)
                if text == 'b0':
                    raise RuntimeError('synthetic failure')
                return text
            finally:
                busy.discard(text[0])

        async def reply_text(self, mid, text):
            replies.append(mid)

        async def reply_card(self, mid, card):
            return 'error-card'

    chat = Chat()
    processor = f.processor(chat, chat, queue=queue, max_concurrent=2)
    ids = [f'a{i}' for i in range(5)] + ['b0', 'b1', 'c0', 'c1']
    for mid in ids:
        f.store.create_if_new(mid, mid, 'other' if mid.startswith('c') else 'chat',
                              'second' if mid.startswith('b') else 'user', mid, chat_type='group')
        await queue.enqueue(mid)
    processor.start()
    try:
        await asyncio.wait_for(started.wait(), 5)
        await wait_for_terminal(f.store, ids[5:])
        checks.check('lane-fairness', 'other chat and other user progress while first lane is blocked',
            ['a0', 'done', 'done'], [','.join(x for x in calls if x.startswith('a')),
            f.store.get('b1').status, f.store.get('c1').status], LANE, 'Schedule independent chat/user lanes fairly.')
        release.set()
        await wait_for_terminal(f.store, ids)
    finally:
        release.set()
        await asyncio.wait_for(processor.stop(), 5)
    checks.check('lane_fairness_isolation_and_drain', 'FIFO and no overlap within each lane',
        [ids, []], [sorted(calls, key=lambda mid: mid[0]), overlaps], LANE, 'Serialize each lane until completion.')
    checks.check('lane-isolation', 'one failed item, all other messages replied and drained',
        ['failed', ['b0'], sorted(set(ids) - {'b0'}), 0],
        [f.store.get('b0').status, [m for m in ids if f.store.get(m).status != 'done'],
        sorted(replies), len(f.store.list_recoverable_unfinished(None, 600))], LANE,
        'Persist failure for that message only and release capacity.')
    # stop() can interrupt active work. Restart entirely from the public recovery list.
    release.clear()
    started.clear()
    for mid in ('d0', 'd1'):
        f.store.create_if_new(mid, mid, 'restart', 'user', mid)
        await queue.enqueue(mid)
    processor.start()
    try:
        await asyncio.wait_for(started.wait(), 5)
    finally:
        await asyncio.wait_for(processor.stop(), 5)
    recovered = f.store.list_recoverable_unfinished(int(time.time()), 600)
    fresh = MessageJobQueue()
    restart = f.processor(chat, chat, queue=fresh)
    release.set()
    for job in recovered:
        await fresh.enqueue(job.message_id)
    restart.start()
    try:
        await wait_for_terminal(f.store, [job.message_id for job in recovered])
    finally:
        await asyncio.wait_for(restart.stop(), 5)
    checks.check('lane-recovery', 'shutdown leaves no orphan or duplicate delivery after recovery',
        [['d0', 'd1'], ['done', 'done'], 0], [[m for m in replies if m.startswith('d')],
        [f.store.get(m).status for m in ('d0', 'd1')], len(f.store.list_recoverable_unfinished(None, 600))],
        LANE + ' src/message_jobs.py:719-735', 'Keep interrupted and waiting items recoverable until terminal.')


SCENARIOS = (dual_region_lease_race, idempotency_and_confirm_race,
             lease_loss_expiry_and_late_report, lane_fairness_isolation_and_drain)
