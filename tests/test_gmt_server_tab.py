import json
import threading
from dataclasses import replace
from unittest.mock import Mock
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from src.config import RuntimeConfig, ServerManagerConfig
from src.conversation import ConversationStore
from src.gmt_server_tab import GMT_TAB_PATH, GmtClient, GmtError, PAGE, QUERY, UPDATE, ServerTab
from src.message_jobs import MessageJobStore
from src.message_worker import MessageJobProcessor, _plan_to_json
from src.muliu_executor import MuliuExecutionError, MuliuExecutor, MuliuHttpClient
from src.muliu_firewall import MuliuFirewall, MuliuFirewallError
from src.muliu_plan import MuliuPlan, MuliuStep, parse_plan
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuScriptCatalog
from src.muliu_worker import ClaimedWorkerJob, MuliuWorker
from src.worker_protocol import parse_execution_result, serialize_execution_result, validate_execution_result_matches_plan
from tests.test_message_worker import FakeAIClient, FakeFeishuClient
from tests.test_muliu_worker import RecordingGatewayClient, make_config

CONFIG = Path(__file__).resolve().parents[1] / "config"


def test_update_posts_only_target_and_tab_fields_and_reads_result():
    requests = []
    server = {"HostNum": 5202, "ServerId": 46, "ServerType": 1, "season": "9", "scenario": "17", "Name": "fixture"}

    def handle(request):
        requests.append((request.method, request.url.path))
        if request.url.path == PAGE:
            return httpx.Response(200, text='<meta name="csrf-token" content="fixture-csrf">')
        if request.url.path == QUERY:
            assert request.url.params["HostNum"] == "5202"
            return httpx.Response(200, json={"code": 0, "data": {"server": server}})
        assert request.url.path == UPDATE
        assert request.headers["X-CSRFToken"] == "fixture-csrf"
        assert parse_qs(request.content.decode(), keep_blank_values=True) == {
            "HostNumList": ["5202"], "ServerNameList": ["5202_46_fixture"], "season": ["10"], "scenario": ["16"],
        }
        server.update(season="10", scenario="16")
        return httpx.Response(200, json={"ret": "SUCCESS"})

    with httpx.Client(base_url="https://gmt.example.test", transport=httpx.MockTransport(handle)) as http:
        result = GmtClient(http).update_tab(ServerTab(5202, 46, 9, 17, "fixture"), 10, 16)
    assert result == ServerTab(5202, 46, 10, 16, "fixture")
    assert requests == [("GET", PAGE), ("GET", QUERY), ("POST", UPDATE), ("GET", QUERY)]


@pytest.mark.parametrize("has_csrf", [False, True])
def test_write_is_blocked_by_missing_csrf_or_changed_snapshot(has_csrf):
    def handle(request):
        assert request.method == "GET"
        if request.url.path == PAGE:
            meta = '<meta name="csrf-token" content="fixture-csrf">' if has_csrf else ""
            return httpx.Response(200, text=meta)
        return httpx.Response(200, json={"code": 0, "data": {"server": {
            "HostNum": 5202, "ServerId": 46, "ServerType": 1, "Name": "fixture", "season": "8", "scenario": "17",
        }}})

    with httpx.Client(base_url="https://gmt.example.test", transport=httpx.MockTransport(handle)) as http:
        error = "记录已变化" if has_csrf else "缺少提交校验字段"
        with pytest.raises(GmtError, match=error):
            GmtClient(http).update_tab(ServerTab(5202, 46, 9, 17, "fixture"), 10, 16)


def test_http_200_can_contain_a_gmt_rejection():
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if request.url.path == PAGE:
            return httpx.Response(200, text='<meta name="csrf-token" content="fixture-csrf">渠道:DEV')
        if request.url.path == QUERY:
            return httpx.Response(200, json={"code": 0, "data": {"server": {
                "HostNum": 5202, "ServerId": 46, "ServerType": 1, "Name": "fixture", "season": "9", "scenario": "17",
            }}})
        assert request.url.path == UPDATE
        return httpx.Response(200, text="ERROR not same ServerNameList:")

    with httpx.Client(base_url="https://gmt.example.test", transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(GmtError, match="未返回修改成功"):
            GmtClient(http).update_tab(ServerTab(5202, 46, 9, 17, "fixture"), 10, 16)
    assert paths == [PAGE, QUERY, UPDATE]


@pytest.mark.asyncio
@pytest.mark.parametrize(("region", "host_num"), [("cn", 2003), ("overseas", 5202)])
@pytest.mark.parametrize("outcome", ["verified", "changed", "unknown"])
async def test_gmt_bot_previews_requires_requester_confirmation_and_verifies_write(tmp_path, outcome, region, host_num):
    class Feishu(FakeFeishuClient):
        async def reply_card(self, message_id, card):
            self.replies.append((message_id, card))
            return "om_card"

    class Planner:
        async def create_plan(self, text):
            return MuliuPlan(f"修改 {host_num} GMT 选服页签", [
                MuliuStep(GMT_TAB_PATH, ["preview", str(host_num), "10", "16"], "读取 GMT 当前值"),
            ])

    paths = []
    server = {"HostNum": host_num, "ServerId": 46, "ServerType": 1, "Name": "fixture", "season": "9", "scenario": "17"}

    def handle(request):
        assert request.url.host == f"{region}.gmt.example.test"
        paths.append(request.url.path)
        if request.url.path == "/login":
            return httpx.Response(200)
        if request.url.path == "/api/login":
            assert json.loads(request.content)["username"] == region
            return httpx.Response(200, json={"code": 0})
        if request.url.path == PAGE:
            return httpx.Response(200, text='<meta name="csrf-token" content="fixture">')
        if request.url.path == QUERY:
            return httpx.Response(200, json={"code": 0, "data": {"server": server}})
        assert request.url.path == UPDATE
        if outcome == "unknown":
            raise httpx.ReadTimeout("no receipt", request=request)
        server.update(season="10", scenario="16")
        return httpx.Response(200, json={"ret": "SUCCESS"})

    catalog = MuliuScriptCatalog(CONFIG / "muliu_script_catalog.md")
    contracts = catalog.read_call_contracts()
    config = replace(make_config(), gmt_origins={
        "cn": "https://cn.gmt.example.test", "overseas": "https://overseas.gmt.example.test",
    })
    firewall = MuliuFirewall(config.muliu, contracts)
    resolver = MuliuPlanRouteResolver(str(CONFIG / "server_environments.json"), contracts)
    gateway = RecordingGatewayClient()
    worker = MuliuWorker(config, firewall, gateway, resolver, call_contracts=contracts)
    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_req", "event", "oc_group", "ou_requester", f"{host_num} 选服页签改到赛季 10 剧本 16", chat_type="group")
    feishu = Feishu()
    processor = MessageJobProcessor(
        replace(config, runtime=RuntimeConfig(role="gateway")), store, ConversationStore(4), FakeAIClient(), feishu,
        operation_planner=Planner(), muliu_firewall=firewall, route_resolver=resolver, script_catalog=catalog,
    )
    with httpx.Client(base_url=config.gmt_origins[region], transport=httpx.MockTransport(handle)) as http:
        worker._gmt_clients[region] = GmtClient(http)
        await processor.process_one("om_req")
        job = store.claim_next_worker_job("test-worker")
        assert job and job.route_region == region and not feishu.replies
        await worker._execute_claimed_job(ClaimedWorkerJob(job.message_id, job.plan_json, job.route_region))
        preview_result = gateway.results[-1][1]
        assert preview_result.succeeded and UPDATE not in paths
        done = store.complete_worker_job("om_req", "test-worker", status="done")
        await processor.present_gmt_preview(done, parse_plan(done.plan_json), preview_result.step_results[0].log)
        pending = store.get("om_req")
        assert pending.status == "awaiting_confirmation"
        card = json.dumps(feishu.replies[0][1], ensure_ascii=False)
        assert "赛季 9 → 10" in card and "剧本 17 → 16" in card
        assert store.claim_next_worker_job("test-worker") is None
        assert store.claim_card_confirmation("om_req", "om_card", "oc_group", "ou_other", pending.confirmation_token, 600) is None
        assert store.claim_card_confirmation("om_req", "om_card", "oc_group", "ou_requester", pending.confirmation_token, 600)
        assert store.queue_for_worker("om_req")
        confirmed = store.claim_next_worker_job("test-worker")
        if outcome == "changed":
            server["scenario"] = "15"
        await worker._execute_claimed_job(ClaimedWorkerJob(confirmed.message_id, confirmed.plan_json, confirmed.route_region))
    result = gateway.results[-1][1]
    assert paths.count("/api/login") == 1
    assert paths.count(UPDATE) == (0 if outcome == "changed" else 1)
    assert result.succeeded == (outcome == "verified")
    assert result.result_unknown == (outcome == "unknown")
    if outcome == "verified":
        assert "赛季 10，剧本 16" in result.step_results[0].log


@pytest.mark.parametrize(("failure_path", "status", "reason"), [
    ("/login", None, "GMT 读取登录页超时。"),
    ("/api/login", 403, "GMT 提交登录失败（HTTP 403）。"),
    (PAGE, 302, "GMT 读取选服列表页失败（HTTP 302）。"),
    (QUERY, 503, "GMT 查询单服记录失败（HTTP 503）。"),
])
def test_gmt_preflight_reports_stage_without_private_response(failure_path, status, reason):
    def handle(request):
        path = request.url.path
        assert path != UPDATE
        if path == failure_path:
            if status is None:
                raise httpx.ReadTimeout("private transport detail", request=request)
            return httpx.Response(status, text="private response body")
        if path == "/login":
            return httpx.Response(200)
        if path == "/api/login":
            return httpx.Response(200, json={"code": 0})
        return httpx.Response(200, text='<meta name="csrf-token" content="fixture">')

    region = "overseas"
    origin = "https://gmt.example.test"
    config = replace(make_config(), gmt_origins={region: origin})
    contracts = MuliuScriptCatalog(CONFIG / "muliu_script_catalog.md").read_call_contracts()
    resolver = MuliuPlanRouteResolver(str(CONFIG / "server_environments.json"), contracts)
    worker = MuliuWorker(config, MuliuFirewall(config.muliu, contracts), RecordingGatewayClient(), resolver)
    plan = MuliuPlan("修改 GMT 页签", [MuliuStep(GMT_TAB_PATH, ["preview", "5202", "10", "17"], "预检")])
    with httpx.Client(base_url=origin, transport=httpx.MockTransport(handle)) as http:
        worker._gmt_clients[region] = GmtClient(http)
        with pytest.raises(MuliuExecutionError) as error:
            worker._execute_gmt_tab(plan.steps[0], region)
    assert str(error.value) == reason


@pytest.mark.parametrize(("location", "relogin"), [
    ("/", True),
    ("http://gmt.example.test/", True),
    ("https://gmt.example.test/login", True),
    ("http://other.example.test/", False),
    ("https://gmt.example.test/elsewhere", False),
])
def test_gmt_refreshes_expired_session_at_configured_https_origin(location, relogin):
    requests = []

    def handle(request):
        requests.append((request.method, request.url.path))
        assert request.url.scheme == "https" and request.url.host == "gmt.example.test"
        if len(requests) == 1:
            return httpx.Response(302, headers={"Location": location})
        assert "session=expired" not in request.headers.get("cookie", "")
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"code": 0})
        return httpx.Response(200, text='<meta name="csrf-token" content="fresh">')

    with httpx.Client(base_url="https://gmt.example.test", follow_redirects=True,
                      transport=httpx.MockTransport(handle)) as http:
        client = GmtClient(http)
        client._csrf = "expired"
        http.cookies.set("session", "expired", domain="gmt.example.test")
        if relogin:
            client.ensure_session("fixture", "fixture")
            assert client._csrf == "fresh"
            assert requests == [("GET", PAGE), ("GET", "/login"), ("POST", "/api/login"), ("GET", PAGE)]
        else:
            with pytest.raises(httpx.HTTPStatusError):
                client.ensure_session("fixture", "fixture")
            assert requests == [("GET", PAGE)]


def test_gmt_tab_routes_only_to_registered_test_servers():
    contracts = MuliuScriptCatalog(CONFIG / "muliu_script_catalog.md").read_call_contracts()
    resolver = MuliuPlanRouteResolver(str(CONFIG / "server_environments.json"), contracts)
    overseas = MuliuStep(GMT_TAB_PATH, ["preview", "5202", "10", "16"], "预检")
    cn = replace(overseas, args=["preview", "2003", "10", "16"])
    assert resolver.resolve(MuliuPlan("GMT", [overseas])).region == "overseas"
    assert resolver.resolve(MuliuPlan("GMT", [cn])).region == "cn"
    for steps in ([replace(cn, args=["preview", "99999999", "10", "16"])], [cn, overseas]):
        with pytest.raises(MuliuRoutingError):
            resolver.resolve(MuliuPlan("GMT", steps))


BASIC = "/home/serverGeneralScript/basic_info.sh"


def query_plan(host, combined=False):
    steps = [MuliuStep(BASIC, [host], "读取基础信息")] if combined else []
    steps.append(MuliuStep(GMT_TAB_PATH, ["query", host], "读取 GMT 选服页签"))
    return MuliuPlan("查询测试服", steps)


def query_setup():
    catalog = MuliuScriptCatalog(CONFIG / "muliu_script_catalog.md")
    contracts = catalog.read_call_contracts()
    config = replace(make_config(), gmt_origins={
        "cn": "https://cn.gmt.example.test", "overseas": "https://overseas.gmt.example.test",
    })
    firewall = MuliuFirewall(config.muliu, contracts)
    routes = MuliuPlanRouteResolver(str(CONFIG / "server_environments.json"), contracts)
    return catalog, contracts, config, firewall, routes


@pytest.mark.parametrize("args", [
    ["query"], ["query", "05201"], ["query", "99"], ["query", "123456789"],
    ["query", "5201", "10"], ["query", "5201", "10", "16"], ["query", "5201", "account"],
    ["query", "5201", "a" * 64], ["other", "5201"],
])
def test_gmt_query_firewall_requires_exact_parameters(args):
    _, _, _, firewall, routes = query_setup()
    plan = MuliuPlan("查询 GMT 页签", [MuliuStep(GMT_TAB_PATH, args, "读取页签")])
    with pytest.raises(MuliuFirewallError):
        firewall.validate(plan)
    with pytest.raises(MuliuRoutingError):
        routes.resolve(plan)


@pytest.mark.parametrize(("path", "args", "reason"), [
    ("/home/serverGeneralScript/shutdown", ["5201"], "仅可与只读查询同单"),
    (GMT_TAB_PATH, ["preview", "5201", "10", "16"], "必须单独发起"),
    (GMT_TAB_PATH, ["apply", "5201", "10", "16", "a" * 64], "必须单独发起"),
])
def test_gmt_firewall_and_router_forbid_mixed_writes_and_tab_changes(path, args, reason):
    _, _, _, firewall, routes = query_setup()
    plan = query_plan("5201")
    plan.steps.append(MuliuStep(path, args, "附加操作"))
    with pytest.raises(MuliuFirewallError, match=reason):
        firewall.validate(plan)
    with pytest.raises(MuliuRoutingError, match=reason):
        routes.resolve(plan)


def test_gmt_query_routing_uses_all_targets_and_requires_contracts():
    _, _, config, firewall, routes = query_setup()
    plan = query_plan("5201", combined=True)
    plan.steps[0] = replace(plan.steps[0], args=["2003"])
    firewall.validate(plan)
    with pytest.raises(MuliuRoutingError) as error:
        routes.resolve(plan)
    assert error.value.cross_region and error.value.unknown_ids == ()
    with pytest.raises(MuliuRoutingError) as error:
        routes.resolve(query_plan("99999999"))
    assert error.value.unknown_ids == ("99999999",) and not error.value.cross_region
    with pytest.raises(MuliuFirewallError, match="缺少受控调用合同"):
        MuliuFirewall(config.muliu).validate(query_plan("5201"))


class QueryFeishu(FakeFeishuClient):
    async def reply_card(self, message_id, card):
        self.replies.append((message_id, card))
        return "om_card"

    async def update_card(self, message_id, card):
        self.replies.append((message_id, card))


def query_processor(tmp_path, plan, runtime="gateway", executor=None):
    catalog, contracts, config, firewall, routes = query_setup()

    class Planner:
        async def create_plan(self, _text):
            return plan

    store = MessageJobStore(tmp_path / "jobs.sqlite3")
    store.initialize()
    store.create_if_new("om_req", "event", "oc_group", "ou_requester", plan.summary, chat_type="group")
    feishu = QueryFeishu()
    processor = MessageJobProcessor(
        replace(config, runtime=RuntimeConfig(role=runtime)), store, ConversationStore(4), FakeAIClient(), feishu,
        operation_planner=Planner(), muliu_firewall=firewall, route_resolver=routes, script_catalog=catalog,
        muliu_executor=executor,
    )
    return processor, store, feishu, MuliuWorker(config, firewall, RecordingGatewayClient(), routes, contracts)


@pytest.mark.asyncio
@pytest.mark.parametrize(("host", "region"), [("5201", "overseas"), ("2003", "cn")])
@pytest.mark.parametrize("combined", [False, True])
async def test_gmt_query_standard_card_worker_and_result(tmp_path, monkeypatch, host, region, combined):
    plan = query_plan(host, combined)
    processor, store, feishu, worker = query_processor(tmp_path, plan)
    calls = []
    if not combined:
        route = replace(worker._config.muliu.routes[region], task_id=0, base_url="")
        worker._config = replace(worker._config, muliu=replace(worker._config.muliu, routes={region: route}))

    class Muliu:
        def __init__(self, config):
            assert combined and config.username == region

        def login(self):
            pass

        def execute_step(self, step):
            assert step == plan.steps[0]
            calls.append("basic")
            return "已查到基础配置\nCookie: private-cookie\n进程：运行中\nAI_OP_END status=success"

    def gmt(request):
        assert request.url.host == f"{region}.gmt.example.test"
        if request.url.path == "/login":
            return httpx.Response(200)
        if request.url.path == "/api/login":
            assert json.loads(request.content) == {"username": region, "password": "secret"}
            return httpx.Response(200, json={"code": 0}, headers={"Set-Cookie": "session=private-gmt-cookie; Path=/"})
        if request.url.path == PAGE:
            return httpx.Response(200, text='<meta name="csrf-token" content="private-csrf">')
        assert request.method == "GET" and request.url.path == QUERY
        assert request.url.params["HostNum"] == host
        calls.append("query")
        return httpx.Response(200, json={"code": 0, "data": {"server": {
            "HostNum": int(host), "ServerId": 47, "ServerType": 1, "Name": "测试服甲",
            "season": "9", "scenario": "17", "signature": "private-signature",
        }}})

    monkeypatch.setattr("src.muliu_executor.MuliuHttpClient", Muliu)
    await processor.process_one("om_req")
    pending = store.get("om_req")
    assert pending.status == "awaiting_confirmation" and pending.route_region == region
    assert feishu.replies and store.claim_next_worker_job("worker") is None
    card = await processor.process_card_action(
        action="confirm_operation", request_message_id="om_req", confirmation_message_id="om_card",
        chat_id="oc_group", user_id="ou_requester", confirmation_token=pending.confirmation_token,
    )
    assert card is not None
    job = store.claim_next_worker_job("worker")
    with httpx.Client(base_url=worker._config.gmt_origins[region], transport=httpx.MockTransport(gmt)) as http:
        worker._gmt_clients[region] = GmtClient(http)
        await worker._execute_claimed_job(ClaimedWorkerJob(job.message_id, job.plan_json, region))
    result = worker._gateway_client.results[-1][1]
    assert calls == (["basic", "query"] if combined else ["query"])
    assert result.succeeded
    validate_execution_result_matches_plan(parse_execution_result(serialize_execution_result(result), max_steps=10), plan)
    done = store.complete_worker_job("om_req", "worker", status="done")
    await processor.present_execution_result(done, result, "om_req")
    detail = feishu.replies[-1][1]["elements"][2]["text"]["content"]
    for expected in (f"服号：{host}", "服名：测试服甲", "GMT ServerId：47", "当前赛季：9", "当前剧本：17",
                     "第 2/2 步 · 读取 GMT 选服页签" if combined else "第 1/1 步 · 读取 GMT 选服页签"):
        assert expected in detail
    if combined:
        assert "第 1/2 步 · 读取基础信息" in detail and "已查到基础配置" in detail and "进程：运行中" in detail
    assert "private-" not in detail and "页签名" not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["query", "preview", "apply"])
async def test_gmt_planned_apply_and_local_execution_are_blocked(tmp_path, mode):
    plan = query_plan("5201", combined=(mode == "query"))
    if mode != "query":
        plan.steps[0].args[:] = [mode, "5201", "10", "16"] + (["a" * 64] if mode == "apply" else [])
    executor = Mock(spec=MuliuExecutor)
    processor, store, feishu, _ = query_processor(tmp_path, plan, "gateway" if mode == "apply" else "local", executor)
    await processor.process_one("om_req")
    assert isinstance(feishu.replies[-1][1], str)
    assert store.claim_next_worker_job("worker") is None
    executor.execute_plan.assert_not_called()
    if mode == "query":
        with pytest.raises(MuliuExecutionError, match="需要分区 Worker"):
            await MuliuExecutor(make_config().muliu).execute_plan(plan)


@pytest.mark.asyncio
@pytest.mark.parametrize("gmt_first", [False, True])
async def test_mixed_worker_keeps_server_manager_route_and_global_step_numbers(monkeypatch, gmt_first):
    _, contracts, config, firewall, routes = query_setup()
    config = replace(config, server_manager=ServerManagerConfig(enabled=True, regions={"cn": "https://sm.example.test"}))
    gateway = RecordingGatewayClient()
    worker = MuliuWorker(config, firewall, gateway, routes, contracts)
    plan = query_plan("2003", combined=True)
    step_routes = ["api", "muliu"]
    if gmt_first:
        plan.steps.reverse()
        step_routes.reverse()
    calls = []

    class ServerManager:
        def server_ids(self):
            return {"game_2003"}

        def server_info(self, host, submission, reason):
            calls.append("api")
            assert host == "2003" and f"-s{step_routes.index('api') + 1}-t1" in submission
            return ["Server Manager 查询输出"]

    def gmt(step, region):
        calls.append("gmt")
        assert step.args == ["query", "2003"] and region == "cn"
        return "GMT 查询输出"

    worker._sm_clients["cn"] = ServerManager()
    monkeypatch.setattr(worker, "_execute_gmt_tab", gmt)
    no_muliu = Mock(side_effect=AssertionError("API/GMT 路线调用了通用 Muliu"))
    monkeypatch.setattr("src.muliu_executor.MuliuHttpClient", no_muliu)
    await worker._execute_claimed_job(ClaimedWorkerJob("om_req", _plan_to_json(plan), "cn", tuple(step_routes)))
    assert calls == (["gmt", "api"] if gmt_first else ["api", "gmt"])
    no_muliu.assert_not_called()
    result = gateway.results[-1][1]
    assert result.succeeded
    validate_execution_result_matches_plan(parse_execution_result(serialize_execution_result(result), max_steps=10), plan)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["basic_failed", "gmt_failed", "gmt_retry", "lease_lost"])
async def test_mixed_worker_keeps_prefix_and_stops_or_retries_in_place(monkeypatch, outcome):
    _, contracts, config, firewall, routes = query_setup()
    gateway = RecordingGatewayClient()
    worker = MuliuWorker(config, firewall, gateway, routes, contracts)
    plan = query_plan("5201", combined=True)
    plan.steps.append(MuliuStep(BASIC, ["5201", "ctime"], "读取服时钟"))
    lost = threading.Event()
    calls = []

    class Muliu:
        def __init__(self, _config):
            pass

        def login(self):
            pass

        def execute_step(self, step):
            calls.append(step.description)
            if outcome == "lease_lost":
                lost.set()
            return "AI_OP_END status=failed error=查询失败" if outcome == "basic_failed" else "查询输出\nAI_OP_END status=success"

    def gmt(request):
        assert request.url.path != UPDATE
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"code": 0})
        if request.url.path == PAGE:
            return httpx.Response(200, text='<meta name="csrf-token" content="fixture">')
        if request.url.path == "/login":
            return httpx.Response(200)
        assert request.url.path == QUERY
        calls.append("query")
        if outcome == "gmt_failed":
            return httpx.Response(404, text="private detail")
        if outcome == "gmt_retry" and calls.count("query") == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"code": 0, "data": {"server": {
            "HostNum": 5201, "ServerId": 47, "ServerType": 1, "Name": "测试服甲", "season": 9, "scenario": 17,
        }}})

    monkeypatch.setattr("src.muliu_executor.MuliuHttpClient", Muliu)
    with httpx.Client(base_url=config.gmt_origins["overseas"], transport=httpx.MockTransport(gmt)) as http:
        worker._gmt_clients["overseas"] = GmtClient(http)
        await worker._execute_and_report(ClaimedWorkerJob("om_req", _plan_to_json(plan), "overseas"), "overseas", lost)
    assert calls == ["读取基础信息"] + {
        "basic_failed": [], "gmt_failed": ["query"], "gmt_retry": ["query", "query", "读取服时钟"], "lease_lost": [],
    }[outcome]
    if outcome == "lease_lost":
        assert not gateway.results
    else:
        result = gateway.results[-1][1]
        validate_execution_result_matches_plan(parse_execution_result(serialize_execution_result(result), max_steps=10), plan)
        assert result.failed_step_number == {"basic_failed": 1, "gmt_failed": 2, "gmt_retry": None}[outcome]
        assert "private detail" not in result.failure_reason
