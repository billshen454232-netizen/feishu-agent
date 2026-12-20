import json

from fastapi.testclient import TestClient

from src.admin_app import create_admin_app
from src.execution_report import ExecutionReportStore, compute_error_signature
from src.muliu_executor import MuliuExecutionResult, MuliuStepResult

HEADERS = {"X-Admin-Request": "1"}


def _store(tmp_path):
    store = ExecutionReportStore(tmp_path / "db.sqlite3")
    store.initialize()
    return store


def _add(store, log, message_id):
    result = MuliuExecutionResult(
        "合服",
        [MuliuStepResult(1, "合服", "/home/serverGeneralScript/exc_server_merge.sh", ["2213"], False, log)],
        failed_step_number=1,
        failure_reason="exit code 255",
    )
    return store.add_candidate(compute_error_signature(result), "诊断 " + log, message_id, "cn 2213")


def _client(store):
    return TestClient(create_admin_app(store), base_url="http://127.0.0.1:8901")


def test_rejects_non_loopback_host_and_missing_admin_header(tmp_path):
    store = _store(tmp_path)
    pattern = _add(store, "ERROR a", "om_1")
    client = _client(store)

    assert TestClient(create_admin_app(store), base_url="http://evil.example").get("/api/summary").status_code == 403
    assert client.post("/api/patterns/batch", json={"ids": [pattern.pattern_id], "action": "delete"}).status_code == 403
    assert store.get_pattern(pattern.pattern_id) is not None


def test_review_flow_approve_revert_edit_delete(tmp_path):
    store = _store(tmp_path)
    a = _add(store, "ERROR a", "om_1")
    b = _add(store, "ERROR b", "om_2")
    client = _client(store)

    assert "执行结果审批台" in client.get("/").text
    assert client.get("/api/summary").json() == {"counts": {"candidate": 2, "verified": 0}, "read_success_mode": "ai"}

    assert client.post("/api/patterns/batch", headers=HEADERS, json={"ids": [a.pattern_id, b.pattern_id], "action": "approve"}).json() == {"changed": 2}
    verified = client.get("/api/patterns?status=verified").json()["patterns"]
    assert {p["pattern_id"] for p in verified} == {a.pattern_id, b.pattern_id}

    client.post("/api/patterns/batch", headers=HEADERS, json={"ids": [b.pattern_id], "action": "revert"})
    assert [p["pattern_id"] for p in client.get("/api/patterns?status=candidate").json()["patterns"]] == [b.pattern_id]

    assert client.put("/api/patterns/{}".format(a.pattern_id), headers=HEADERS, json={"diagnosis": "人工修订"}).status_code == 200
    assert store.get_pattern(a.pattern_id).diagnosis == "人工修订"
    assert client.put("/api/patterns/{}".format(a.pattern_id), headers=HEADERS, json={"diagnosis": "  "}).status_code == 400

    client.post("/api/patterns/batch", headers=HEADERS, json={"ids": [a.pattern_id], "action": "delete"})
    assert store.get_pattern(a.pattern_id) is None
    assert client.post("/api/patterns/batch", headers=HEADERS, json={"ids": [b.pattern_id], "action": "drop"}).status_code == 400


def test_mode_switch_and_samples(tmp_path):
    store = _store(tmp_path)
    pattern = _add(store, "ERROR a", "om_1")
    store.record_artifact("om_1", "failed", "ai_new", "❌ 执行失败：合服")
    client = _client(store)

    assert client.put("/api/settings/read-success-mode", headers=HEADERS, json={"mode": "template"}).json() == {"read_success_mode": "template"}
    assert store.read_success_mode() == "template"
    assert client.put("/api/settings/read-success-mode", headers=HEADERS, json={"mode": "x"}).status_code == 400

    samples = client.get("/api/patterns/{}/samples".format(pattern.pattern_id)).json()["samples"]
    assert [s["message_id"] for s in samples] == ["om_1"]


def test_message_routing_settings_switch_and_persist_group_changes(tmp_path):
    store = _store(tmp_path)
    client = _client_with(create_admin_app(store, wiki_chat_routing_available=True))
    mode_url = "/api/settings/message-routing-mode"
    groups_url = "/api/settings/message-routing-groups"
    assert "编辑群线路" in client.get("/").text
    assert client.get("/api/summary").json()["message_routing_mode"] == "planner"
    assert client.put(mode_url, headers=HEADERS, json={"mode": "wiki_group"}).status_code == 409
    assert client.put(mode_url, headers=HEADERS, json={"mode": "bad"}).status_code == 400
    groups = {"wiki": ["oc_wiki"], "operations": ["oc_ops"]}
    assert client.put(groups_url, json=groups).status_code == 403
    assert client.put(groups_url, headers=HEADERS, json={**groups, "wiki": ["ou_wrong"]}).status_code == 400
    assert client.put(groups_url, headers=HEADERS, json={**groups, "wiki": ["oc_ops"]}).status_code == 400
    assert client.put(groups_url, headers=HEADERS, json=groups).json() == {
        "message_routing_groups": {"oc_wiki": "wiki", "oc_ops": "operations"},
        "recomputed_audit_items": 0,
    }
    assert client.put(mode_url, headers=HEADERS, json={"mode": "wiki_group"}).status_code == 200
    assert client.put(groups_url, headers=HEADERS, json={**groups, "wiki": []}).status_code == 409
    assert client.put(groups_url, headers=HEADERS, json={**groups, "wiki": ["oc_new"]}).status_code == 200
    reopened = _store(tmp_path)
    assert reopened.message_routing_mode() == "wiki_group"
    assert reopened.message_routing_groups() == {"oc_new": "wiki", "oc_ops": "operations"}
    assert client.put(mode_url, json={"mode": "planner"}).status_code == 403
    assert client.put(mode_url, headers=HEADERS, json={"mode": "planner"}).status_code == 200
    assert reopened.message_routing_mode() == "planner"
    assert reopened.message_routing_groups()["oc_new"] == "wiki"


def test_admin_server_binds_loopback_only(tmp_path):
    import socket
    import time

    import httpx

    from src.admin_app import ADMIN_HOST, AdminServer

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = AdminServer(create_admin_app(_store(tmp_path)), port=port)
    server.start()
    try:
        deadline = time.monotonic() + 5
        response = None
        while time.monotonic() < deadline:
            try:
                response = httpx.get("http://127.0.0.1:{}/api/summary".format(port), trust_env=False)
                break
            except httpx.ConnectError:
                time.sleep(0.05)
        assert response is not None and response.status_code == 200
        assert ADMIN_HOST == "127.0.0.1"
        assert server._server.config.host == "127.0.0.1"
    finally:
        server.stop()


def test_recent_executions_view_joins_request_and_reading(tmp_path):
    from src.message_jobs import MessageJobStore

    jobs = MessageJobStore(tmp_path / "db.sqlite3")
    jobs.initialize()
    jobs.create_if_new("om_q", "evt_q", "oc", "ou", "查询2007服务器状态 password=hunter2")
    store = _store(tmp_path)
    store.record_artifact("om_q", "done", "ai_read", "✅ 执行完成：查询 2007 服")
    store.enqueue_interpretation("om_q", "read_success", {"summary": "s", "step_results": []})
    store.claim_interpretation("om_q")
    store.finish_interpretation("om_q", "done", summary="2007 已开服", model_name="gpt-5.6-terra", elapsed_ms=6731)
    store.record_artifact("om_w", "done", "template", "✅ 执行完成：启服")

    rows = _client(store).get("/api/executions").json()["executions"]

    by_id = {row["message_id"]: row for row in rows}
    assert by_id["om_q"]["request_text"].startswith("查询2007服务器状态")
    assert "hunter2" not in by_id["om_q"]["request_text"]
    assert by_id["om_q"]["model_name"] == "gpt-5.6-terra"
    assert by_id["om_q"]["elapsed_ms"] == 6731
    assert by_id["om_q"]["ai_summary"] == "2007 已开服"
    assert by_id["om_w"]["report_source"] == "template" and by_id["om_w"]["model_name"] == ""
    client = _client(store)
    assert "最近执行" in client.get("/").text
    compact = client.get("/api/executions?include_details=false").json()["executions"]
    by_id = {row["message_id"]: row for row in compact}
    assert by_id["om_q"]["model_name"] == "gpt-5.6-terra"
    assert all("summary_text" not in row and "ai_summary" not in row for row in compact)
    assert client.get("/api/executions/om_q").json() == {
        "summary_text": "✅ 执行完成：查询 2007 服",
        "ai_summary": "2007 已开服",
    }
    assert client.get("/api/executions/om_w").json()["ai_summary"] == ""
    assert client.get("/api/executions/missing").status_code == 404


def test_execution_detail_returns_all_steps_and_failure_tail_beyond_4000(tmp_path):
    from src.muliu_executor import MuliuExecutionResult, MuliuStepResult
    from src.operation_message import format_execution_result

    store = _store(tmp_path)
    steps = [MuliuStepResult(i, name, name + ".sh", [], True, "clear output\n" * 500)
             for i, name in enumerate(("clear", "prepare", "check"), 1)]
    steps.append(MuliuStepResult(4, "合服", "exc_server_merge.sh", [], False,
                                 "progress\n" * 800 + "password=synthetic-secret\nERROR: merge conflict"))
    result = MuliuExecutionResult("合服", steps, failed_step_number=4, failure_reason="exit_code=1")
    summary = format_execution_result(result, for_artifact=True)
    store.record_artifact("om_merge", "failed", "candidate_template", summary)
    detail = _client(store).get("/api/executions/om_merge").json()["summary_text"]
    assert detail == summary and detail.index("ERROR: merge conflict") > 4000
    assert "synthetic-secret" not in detail and "已脱敏" in detail
    for i, step in enumerate(steps, 1):
        status = "✅" if step.succeeded else "❌"
        assert f"{i}/4 {status} {step.description}\n脚本：{step.path}" in detail


def test_outcome_verdict_endpoint(tmp_path):
    store = _store(tmp_path)
    pattern = _add(store, "ERROR a", "om_1")
    client = _client(store)

    assert client.put("/api/patterns/{}/outcome".format(pattern.pattern_id), headers=HEADERS, json={"outcome": "warning"}).json() == {"outcome": "warning"}
    assert store.get_pattern(pattern.pattern_id).outcome == "warning"
    assert client.put("/api/patterns/{}/outcome".format(pattern.pattern_id), headers=HEADERS, json={"outcome": "ok"}).status_code == 400
    assert client.put("/api/patterns/999/outcome", headers=HEADERS, json={"outcome": "failure"}).status_code == 404


def test_recent_executions_include_planning_model_and_requester(tmp_path):
    from src.message_jobs import MessageJobStore

    jobs = MessageJobStore(tmp_path / "db.sqlite3")
    jobs.initialize()
    jobs.create_if_new("om_p", "evt_p", "oc", "ou_abc123", "查询7020服务器信息")
    jobs.record_planning("om_p", "gpt-6-luna", 7100, 2)
    jobs.set_user_name("om_p", "沈涛")
    store = _store(tmp_path)
    store.record_artifact("om_p", "done", "template", "✅ 执行完成")

    row = _client(store).get("/api/executions").json()["executions"][0]

    assert row["user_id"] == "ou_abc123"
    assert row["user_name"] == "沈涛"
    assert (row["planning_model"], row["planning_ms"], row["planning_calls"]) == ("gpt-6-luna", 7100, 2)
    assert "需求分析" in _client(store).get("/").text


def test_patterns_and_executions_are_paginated(tmp_path):
    store = _store(tmp_path)
    for index in range(5):
        _add(store, "ERROR {}".format(index), "om_{}".format(index))
        store.record_artifact("om_{}".format(index), "failed", "template", "x", now=1000 + index)
    client = _client(store)

    first = client.get("/api/patterns?status=candidate&page=1&page_size=2").json()
    last = client.get("/api/patterns?status=candidate&page=3&page_size=2").json()
    runs = client.get("/api/executions?page=2&page_size=2").json()

    assert (first["total"], len(first["patterns"]), len(last["patterns"])) == (5, 2, 1)
    assert {p["pattern_id"] for p in first["patterns"]}.isdisjoint({p["pattern_id"] for p in last["patterns"]})
    assert runs["total"] == 5 and [r["message_id"] for r in runs["executions"]] == ["om_2", "om_1"]
    assert client.get("/api/executions?page=0&page_size=999").json()["page_size"] == 100


def test_admin_server_does_not_touch_process_logging(tmp_path):
    import logging

    from src.admin_app import AdminServer

    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    before = {name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers)) for name in names}

    AdminServer(create_admin_app(_store(tmp_path)), port=1)

    assert {name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers)) for name in names} == before


# ---------------------------------------------------------------- Q&A review


class _QaAI:
    def __init__(self):
        self.prompts = []

    async def generate(self, history, prompt):
        self.prompts.append(prompt)
        if "输出一个 JSON 对象" in prompt:
            return json.dumps({
                "canonical_question": "对外开服和普通开服的区别", "category": "开服", "keywords": ["对外", "op"],
                "scripts": ["control_is_pub.sh"],
                "doc_fixes": [{"doc_path": "knowledge/docs/control_is_pub.md", "original_excerpt": "op：外部体验开服。",
                               "proposed_excerpt": "op：对外开服。", "reason": "补充说法"}],
            }, ensure_ascii=False)
        return "修正后的回答"


def _qa_client(tmp_path):
    from src.qa_library import QaService, QaStore

    docs = tmp_path / "kb" / "docs"
    docs.mkdir(parents=True)
    (docs / "control_is_pub.md").write_text("# control_is_pub.sh\n\nop：外部体验开服。\n", encoding="utf-8")
    qa_store = QaStore(tmp_path / "db.sqlite3")
    qa_store.initialize()
    qa_store.record("om_q", "对外和开服啥区别", "错误回答", sources={"docs": ["knowledge/docs/control_is_pub.md"], "archives": []},
                    model="luna", elapsed_ms=800)
    ai = _QaAI()
    service = QaService(answer_client=ai, curation_client=ai, capability_context=lambda: "注册表", catalog_text=lambda: "c",
                        store=qa_store, knowledge_root=tmp_path / "kb")
    return _client_with(create_admin_app(_store(tmp_path), qa_service=service)), qa_store, ai


def _client_with(app):
    return TestClient(app, base_url="http://127.0.0.1:8901")


def test_qa_review_correct_archive_and_doc_fix_flow(tmp_path):
    client, qa_store, ai = _qa_client(tmp_path)

    summary = client.get("/api/summary").json()
    assert summary["qa"]["pending"] == 1 and summary["doc_fixes"]["pending"] == 0
    listed = client.get("/api/qa?status=pending").json()
    assert listed["total"] == 1 and listed["items"][0]["answer"] == "错误回答"

    corrected = client.post("/api/qa/om_q/correct", headers=HEADERS, json={"correction": "对外是 op 模式"}).json()
    assert corrected["round"] == 1 and corrected["answer"] == "修正后的回答"
    assert "对外是 op 模式" in ai.prompts[-1]
    assert client.get("/api/qa?status=correcting").json()["items"][0]["revisions"][0]["answer"] == "修正后的回答"

    draft = client.post("/api/qa/om_q/draft", headers=HEADERS).json()
    assert draft["answer"] == "修正后的回答" and len(draft["doc_fixes"]) == 1

    archived = client.post("/api/qa/om_q/archive", headers=HEADERS, json=dict(draft, doc_fixes=draft["doc_fixes"])).json()
    assert archived == {"archive_id": 1, "doc_fixes": 1}
    assert qa_store.get_record("om_q")["status"] == "archived"
    library = client.get("/api/qa-archive?status=active").json()
    assert library["items"][0]["canonical_question"] == "对外开服和普通开服的区别" and library["items"][0]["stale"] is False

    fix = client.get("/api/doc-fixes?status=pending").json()["items"][0]
    assert client.put("/api/doc-fixes/{}".format(fix["suggestion_id"]), headers=HEADERS,
                      json={"status": "accepted", "proposed_excerpt": "op：对外（外部体验）开服。"}).status_code == 200
    assert client.put("/api/doc-fixes/{}".format(fix["suggestion_id"]), headers=HEADERS, json={"status": "applied"}).status_code == 400
    assert client.get("/api/doc-fixes?status=accepted").json()["items"][0]["proposed_excerpt"] == "op：对外（外部体验）开服。"

    assert client.put("/api/qa-archive/1", headers=HEADERS, json={"status": "retired"}).status_code == 200
    assert client.get("/api/qa-archive?status=retired").json()["total"] == 1
    assert client.delete("/api/qa-archive/1", headers=HEADERS).status_code == 200


def test_qa_dismiss_restore_and_validation(tmp_path):
    client, qa_store, _ai = _qa_client(tmp_path)

    assert client.post("/api/qa/om_q/correct", headers=HEADERS, json={"correction": " "}).status_code == 400
    assert client.post("/api/qa/om_x/correct", headers=HEADERS, json={"correction": "x"}).status_code == 404
    client.post("/api/qa/om_q/dismiss", headers=HEADERS)
    assert qa_store.get_record("om_q")["status"] == "dismissed"
    assert client.post("/api/qa/om_q/correct", headers=HEADERS, json={"correction": "x"}).status_code == 409
    client.post("/api/qa/om_q/restore", headers=HEADERS)
    assert qa_store.get_record("om_q")["status"] == "pending"
    assert client.post("/api/qa/om_q/archive", headers=HEADERS, json={"canonical_question": "", "answer": "a"}).status_code == 400
    assert "问答" in client.get("/").text and "文档修正" in client.get("/").text


def test_plan_board_page_and_api(tmp_path):
    from src.plan_board import PlanStore

    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({
        "meta": {"title": "飞书机器人 · 项目计划", "principle": "计划即备忘"},
        "areas": ["执行链", "其他"],
        "steps": [
            {"id": "01", "status": "active", "area": "执行链", "title": "A", "desc": "d", "done": ["x"], "current": ["y"], "remaining": []},
            {"id": "02", "status": "todo", "area": "其他", "title": "B", "desc": "", "done": [], "current": [], "remaining": ["z"]},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    plans = PlanStore(tmp_path / "db.sqlite3")
    plans.initialize(seed)
    client = TestClient(create_admin_app(_store(tmp_path), plan_store=plans), base_url="http://127.0.0.1:8901")

    page = client.get("/plan")
    assert page.status_code == 200 and "/api/plan" in page.text and page.headers["cache-control"] == "no-cache"
    data = client.get("/api/plan").json()
    assert data["total"] == 2 and data["counts"] == {"done": 0, "verifying": 0, "active": 1, "todo": 1}
    queue = client.get("/api/plan?status=active,todo").json()
    assert [step["id"] for step in queue["steps"]] == ["01", "02"] and queue["total"] == 2

    tunnel = dict(HEADERS, **{"X-Admin-Operator": "claude-code"})
    updated = client.put("/api/plan/steps/01", headers=tunnel, json={"status": "done", "note": "上线验证通过"}).json()
    assert updated["status"] == "done" and updated["updated_by"] == "claude-code"
    verifying = client.put("/api/plan/steps/02", headers=tunnel, json={"status": "verifying"}).json()
    assert verifying["status"] == "verifying"
    assert [step["id"] for step in client.get("/api/plan?status=verifying").json()["steps"]] == ["02"]
    assert client.get("/api/plan").json()["counts"]["verifying"] == 1
    assert "待验收" in page.text
    assert client.put("/api/plan/steps/01", headers=HEADERS, json={"status": "obsolete"}).status_code == 400
    assert client.put("/api/plan/steps/99", headers=HEADERS, json={"status": "done"}).status_code == 404
    created = client.post("/api/plan/steps", headers=HEADERS, json={"title": "新想法", "area": "其他"}).json()
    assert created["id"] == "03" and created["status"] == "todo"
    assert client.delete("/api/plan/steps/02", headers=HEADERS).status_code == 200
    events = client.get("/api/plan/events?step_id=01").json()["events"]
    assert {e["field"] for e in events} == {"status", "note"}

    migrated = client.post("/api/plan/migrate-local", headers=HEADERS, json={
        "overrides": {"03": "active", "01": "done", "77": "done"}, "notes": {"03": {"note": "旧批注", "question": ""}},
    }).json()
    assert migrated == {"statuses": 1, "notes": 1}
    assert plans.get_step("03")["note"] == "旧批注"

    assert client.get("/api/plan", headers={"X-Admin-Proxy": "cloudflare-access"}).status_code == 403
    assert TestClient(create_admin_app(_store(tmp_path)), base_url="http://127.0.0.1:8901").get("/plan").status_code == 404
    assert 'href="/plan"' in client.get("/").text


def test_rewrite_diagnosis_returns_a_draft_around_reviewer_notes(tmp_path):
    store = _store(tmp_path)
    pattern = _add(store, "ERROR src_zone_id对应的服未配置name", "om_rw")

    class FakeAI:
        prompts = []

        async def generate(self, history, prompt):
            self.prompts.append(prompt)
            return "现象：合服报 src_zone_id 未配置 name。\n原因：GMT 系统未注册对应战区服信息。\n处理办法：在 GMT 服务器列表与开服系统中加上 zone。"

    ai = FakeAI()
    client = TestClient(create_admin_app(store, review_client=ai), base_url="http://127.0.0.1:8901")
    notes = "旧推测\n服务端恢复报错原因是GMT系统未注册对应战区服信息\n开服系统 导入逻辑服 手动注册基础信息注册到ServerInfo中 加上zone"

    response = client.post(f"/api/patterns/{pattern.pattern_id}/rewrite", headers=HEADERS, json={"diagnosis": notes})

    assert response.status_code == 200 and "GMT 系统未注册" in response.json()["diagnosis"]
    assert "已确认事实" in ai.prompts[0] and "GMT系统未注册对应战区服信息" in ai.prompts[0]
    assert "src_zone_id对应的服未配置name" in ai.prompts[0]  # key error lines are part of the context
    assert store.get_pattern(pattern.pattern_id).diagnosis == "诊断 ERROR src_zone_id对应的服未配置name"  # not saved
    assert client.post("/api/patterns/999/rewrite", headers=HEADERS, json={"diagnosis": "x"}).status_code == 404
    assert client.post(f"/api/patterns/{pattern.pattern_id}/rewrite", headers=HEADERS, json={"diagnosis": " "}).status_code == 400
    no_ai = TestClient(create_admin_app(store), base_url="http://127.0.0.1:8901")
    assert no_ai.post(f"/api/patterns/{pattern.pattern_id}/rewrite", headers=HEADERS, json={"diagnosis": notes}).status_code == 503
    assert "AI 按人工说明重写" in client.get("/").text


def test_reviewer_marks_and_lists_unsatisfied_answers(tmp_path):
    client, qa_store, _ = _qa_client(tmp_path)
    assert client.post("/api/qa/om_q/feedback", json={"vote": "down"}).status_code == 403  # admin header required
    assert client.post("/api/qa/om_q/feedback", headers=HEADERS, json={"vote": "up"}).status_code == 400
    assert client.post("/api/qa/om_missing/feedback", headers=HEADERS, json={"vote": "down"}).status_code == 404
    assert client.post("/api/qa/om_q/feedback", headers=HEADERS, json={"vote": "down"}).json() == {"feedback": "down"}
    listed = client.get("/api/qa?status=unsatisfied").json()
    assert listed["total"] == 1 and listed["items"][0]["feedback"] == "down"
    assert client.get("/api/summary").json()["qa"]["unsatisfied"] == 1
    client.post("/api/qa/om_q/feedback", headers=HEADERS, json={"vote": ""})
    assert client.get("/api/qa?status=unsatisfied").json()["total"] == 0


def test_team_kb_record_archives_into_its_own_domain(tmp_path):
    client, qa_store, _ = _qa_client(tmp_path)
    qa_store.record("om_kb", "浮桥谁测的", "金阳", sources={"team_kb": [{"title": "浮桥 用例集", "group": "赛季组", "owner": "金阳"}]},
                    model="m", elapsed_ms=1, domain="team_kb")
    archived = client.post("/api/qa/om_kb/archive", headers=HEADERS, json={
        "canonical_question": "浮桥由谁测试", "answer": "唐黎艳", "category": "知识库", "keywords": "浮桥", "scripts": "浮桥 用例集"}).json()
    entry = qa_store.get_archive(archived["archive_id"])
    assert entry["domain"] == "team_kb" and entry["catalog_digest"] == "" and qa_store.active_archive() == []


def test_index_page_is_not_cached_by_the_browser(tmp_path):
    response = _client_with(create_admin_app(_store(tmp_path))).get("/")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-cache"


def _filled_workbook(rows):
    import io

    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["编号", "问题", "正确回答", "填写人"])
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_unsatisfied_answers_round_trip_through_excel_and_archive_in_one_go(tmp_path):
    import base64
    import io

    import openpyxl

    client, qa_store, _ = _qa_client(tmp_path)
    qa_store.record("om_kb", "浮桥谁测的", "金阳", sources={"team_kb": [{"title": "浮桥 用例集", "group": "赛季组", "owner": "金阳",
                                                                      "path": "赛季组/金阳/浮桥用例集.md"}]},
                    model="m", elapsed_ms=1, domain="team_kb")
    qa_store.record("om_done", "已处理", "x", sources={}, model="m", elapsed_ms=1)
    qa_store.set_record_status("om_done", "archived")
    for mid in ("om_q", "om_kb"):
        qa_store.set_feedback(mid, "down")

    exported = client.get("/api/qa/export?status=unsatisfied")
    assert exported.status_code == 200 and "filename*=UTF-8''" in exported.headers["content-disposition"]
    sheet = openpyxl.load_workbook(io.BytesIO(exported.content)).active
    rows = list(sheet.iter_rows(values_only=True))
    assert rows[0][:5] == ("编号", "时间", "提问人", "类型", "问题") and rows[0][7:] == ("正确回答", "填写人")
    assert {r[0]: r[3] for r in rows[1:]} == {"om_q": "脚本资料", "om_kb": "组内知识库"}

    data = _filled_workbook([["om_kb", "浮桥谁测的", "唐黎艳测的", "张三"], ["om_q", "x", "", ""],
                             ["om_done", "x", "迟到的回答", ""], ["om_nope", "x", "回答", ""]])
    result = client.post("/api/qa/import", headers=HEADERS, json={"content": base64.b64encode(data).decode()}).json()
    assert result["imported"] == 1 and result["problems"] == ["第 4 行已处理（已归档），跳过", "第 5 行编号不存在"]
    pending = client.get("/api/qa?status=imported").json()["items"]
    assert [r["message_id"] for r in pending] == ["om_kb"]
    assert pending[0]["revisions"][-1]["answer"] == "唐黎艳测的" and pending[0]["revisions"][-1]["model"] == "excel-import"
    assert client.get("/api/qa?status=unsatisfied").json()["total"] == 1  # om_q is still waiting for an answer

    assert client.post("/api/qa/import", headers=HEADERS, json={"content": "bm90IGEgemlw"}).status_code == 400
    assert client.post("/api/qa/archive-imported", headers=HEADERS).json() == {"archived": 1}
    entry = qa_store.active_archive("team_kb")[0]
    assert (entry["canonical_question"], entry["answer"], entry["category"], entry["scripts"]) == (
        "浮桥谁测的", "唐黎艳测的", "知识库", "浮桥 用例集")
    assert qa_store.get_record("om_kb")["status"] == "archived"


def test_admin_can_continue_correction_on_imported_team_kb_answers(tmp_path):
    client, qa_store, _ = _qa_client(tmp_path)
    qa_store.record("om_kb", "浮桥谁测的", "待纠正的回答", sources={}, model="m", elapsed_ms=1, domain="team_kb")
    for message_id in ("om_kb", "om_q"):
        qa_store.import_answer(message_id, "Excel 回答", filler="评审", operator="admin")
    response = client.post("/api/qa/om_kb/correct", headers=HEADERS, json={"correction": "补充正确说明"})
    assert response.status_code == 200 and response.json()["round"] == 2
    assert qa_store.get_record("om_kb")["status"] == "correcting"
    assert client.post("/api/qa/om_q/correct", headers=HEADERS, json={"correction": "补充说明"}).status_code == 409


def test_correct_answers_can_be_dismissed_with_a_thumbs_up(tmp_path):
    client, qa_store, _ = _qa_client(tmp_path)
    assert client.post("/api/qa/om_q/dismiss", headers=HEADERS, json={"correct": True}).json() == {"status": "dismissed"}
    record = qa_store.get_record("om_q")
    assert record["status"] == "dismissed" and record["feedback"] == "up"


def test_team_kb_archive_is_flagged_after_its_feature_is_uploaded_again(tmp_path):
    from src.team_kb_questions import TeamKbQuestionStore

    client, qa_store, _ = _qa_client(tmp_path)
    qa_store.record("om_kb", "浮桥谁测的", "金阳", sources={"team_kb": [{"title": "浮桥", "path": "赛季组/金阳/浮桥.md"}]},
                    model="m", elapsed_ms=1, domain="team_kb")
    archive_id = qa_store.add_archive(source_message_id="om_kb", canonical_question="浮桥谁测的", answer="金阳",
                                      category="知识库", keywords="", scripts="", catalog_digest="", operator="me",
                                      domain="team_kb", now=1000)
    features = TeamKbQuestionStore(tmp_path / "db.sqlite3")
    features.initialize()
    features.replace_features([{"path": "赛季组/金阳/浮桥.md", "title": "浮桥", "updated_at": 999}])
    assert client.get("/api/qa-archive?status=active").json()["items"][0]["stale"] is False
    features.replace_features([{"path": "赛季组/金阳/浮桥.md", "title": "浮桥", "updated_at": 2000}])
    assert client.get("/api/qa-archive?status=active").json()["items"][0]["stale"] is True
    client.put("/api/qa-archive/{}".format(archive_id), headers=HEADERS, json={"answer": "金阳（已复核）"})
    assert client.get("/api/qa-archive?status=active").json()["items"][0]["stale"] is False  # saving = reviewed


def test_qa_record_can_be_deleted_from_review_queue(tmp_path):
    client, qa_store, _ = _qa_client(tmp_path)
    assert client.delete("/api/qa/om_q").status_code == 403  # admin header required
    assert client.delete("/api/qa/om_missing", headers=HEADERS).status_code == 404
    assert 'data-qa="delete-record"' in client.get("/").text
    assert client.delete("/api/qa/om_q", headers=HEADERS).json() == {"status": "deleted"}
    assert qa_store.get_record("om_q") is None
    assert client.get("/api/qa?status=pending").json()["total"] == 0


def test_team_kb_reviews_accept_routine_uploads_without_hits_and_wake_sync(tmp_path):
    from src.team_kb_reviews import TeamKbReviewStore, parse_review_item

    store = _store(tmp_path)
    reviews = TeamKbReviewStore(tmp_path / "db.sqlite3")
    reviews.initialize()
    routine = parse_review_item({
        "id": "20261208-120000-abcdef01",
        "uploader": "滕景霖",
        "group": "战斗组",
        "owner": "滕景霖",
        "name": "全量.md",
        "path": "战斗组/全量.md",
        "title": "全量知识库",
        "cases": 0,
        "hits": [],
        "kind": "routine",
        "preview": "### 武将：陆抗\n自带战法：文武兼资",
        "uploaded_at": 1000,
    })
    assert routine["review_kind"] == "routine" and "文武兼资" in routine["preview"]
    sensitive = parse_review_item({
        "id": "20261208-120001-abcdef02",
        "uploader": "沈涛",
        "group": "系统组",
        "owner": "沈涛",
        "name": "pw.md",
        "path": "系统组/沈涛/pw.md",
        "title": "pw",
        "cases": 0,
        "hits": [{"kind": "密码", "line": 2, "context": "密码：***22"}],
        "preview": "SHOULD BE STRIPPED",
        "uploaded_at": 1001,
    })
    assert sensitive["review_kind"] == "sensitive" and sensitive["preview"] == ""
    assert reviews.report([routine, sensitive]) == 2

    woken = []

    class FakeBroker:
        def wake_sync(self):
            woken.append(True)

    client = TestClient(
        create_admin_app(store, team_kb_reviews=reviews, team_kb_model_broker=FakeBroker()),
        base_url="http://127.0.0.1:8901",
    )
    listed = client.get("/api/team-kb/reviews?status=pending").json()
    assert listed["total"] == 2
    assert client.post("/api/team-kb/reviews/20261208-120000-abcdef01/decision", headers=HEADERS, json={"action": "approve"}).status_code == 200
    assert woken == [True]


def test_admin_team_kb_backups_endpoints_and_ui_tab(tmp_path):
    store = _store(tmp_path)
    calls = []

    class FakeBroker:
        async def run_task(self, kind, payload, *, timeout=20.0):
            calls.append((kind, payload))
            if kind == "kb_backups_list":
                return {
                    "snapshots": [{"id": "20261208-030000-daily", "kind": "daily", "created_at": 1700000000, "feature_count": 2, "case_count": 5, "size_bytes": 1024}],
                    "commits": [{"sha": "1234567abcdef", "short_sha": "1234567", "timestamp": 1700000100, "author": "沈涛", "subject": "upload", "files": [{"status": "A", "path": "a.md"}]}],
                    "backup_dir": "/opt/team-kb-backups",
                    "keep_per_kind": 7,
                    "daily_hour": 3,
                }
            if kind == "kb_backup_create":
                return {"id": "20261208-163000-manual", "kind": "manual"}
            if kind == "kb_restore_preview":
                return {"mode": payload["mode"], "target": payload["target"], "restore": [], "overwrite": ["a.md"], "delete": [], "conflicts": [], "can_apply": True}
            if kind == "kb_restore_apply":
                return {"ok": True, "pre_restore_id": "20261208-163100-pre-restore"}
            raise AssertionError(kind)

    client = TestClient(create_admin_app(store, team_kb_model_broker=FakeBroker()), base_url="http://127.0.0.1:8901")
    html = client.get("/").text
    assert 'data-tab="kbbackup"' in html and "通过并放行入库" in html
    assert client.get("/api/team-kb/backups").json()["total"] == 2
    assert client.post("/api/team-kb/backups", headers=HEADERS, json={"note": "手工备份"}).json()["id"] == "20261208-163000-manual"
    assert client.post("/api/team-kb/backups/preview", headers=HEADERS, json={"mode": "snapshot", "target": "20261208-030000-daily"}).json()["can_apply"] is True
    assert client.post("/api/team-kb/backups/restore", headers=HEADERS, json={"mode": "snapshot", "target": "20261208-030000-daily"}).json()["pre_restore_id"] == "20261208-163100-pre-restore"
    assert [c[0] for c in calls] == ["kb_backups_list", "kb_backup_create", "kb_restore_preview", "kb_restore_apply"]


def test_admin_qa_renders_and_returns_round_timings(tmp_path):
    from src.qa_library import QaService, QaStore

    store = _store(tmp_path)
    qa_store = QaStore(tmp_path / "db.sqlite3")
    qa_store.initialize()
    timings = [
        {"round": 1, "ms": 3400, "stop": "toolUse", "tools": ["search_wiki"]},
        {"round": 2, "ms": 2100, "stop": "stop"},
    ]
    qa_store.record(
        "om_rt",
        "举荐是哪个赛季的特色玩法",
        "S7 汉祚黄天",
        sources={"team_kb": []},
        model="MiniMax-M4",
        elapsed_ms=5500,
        domain="team_kb",
        round_timings=timings,
    )
    client = TestClient(
        create_admin_app(store, qa_service=QaService(answer_client=None, store=qa_store)),
        base_url="http://127.0.0.1:8901",
    )
    html = client.get("/").text
    assert "formatRoundTimings" in html
    items = client.get("/api/qa?status=pending").json()["items"]
    assert len(items) == 1 and items[0]["round_timings"] == timings


def test_message_routing_groups_supports_optional_wiki_group_hints(tmp_path):
    store = _store(tmp_path)
    client = _client_with(create_admin_app(store, wiki_chat_routing_available=True))
    groups_url = "/api/settings/message-routing-groups"
    res = client.put(groups_url, headers=HEADERS, json={
        "wiki": ["oc_battle 战斗组", "oc_general", "oc_season|赛季组"],
        "operations": ["oc_ops"],
    })
    assert res.status_code == 200
    assert res.json() == {
        "message_routing_groups": {"oc_battle": "wiki", "oc_general": "wiki", "oc_season": "wiki", "oc_ops": "operations"},
        "wiki_group_hints": {"oc_battle": "战斗组", "oc_season": "赛季组"},
        "recomputed_audit_items": 0,
    }
    assert client.put(groups_url, headers=HEADERS, json={"wiki": ["oc_battle bad*group"], "operations": []}).status_code == 400
    assert client.get("/api/summary").json()["wiki_group_hints"] == {"oc_battle": "战斗组", "oc_season": "赛季组"}
    assert _store(tmp_path).wiki_group_hints() == {"oc_battle": "战斗组", "oc_season": "赛季组"}


def test_saving_routing_groups_recomputes_pending_audit_items(tmp_path):
    from src.team_kb_audit import TeamKbAuditStore
    from src.team_kb_questions import TeamKbQuestionStore

    store = _store(tmp_path)
    audit = TeamKbAuditStore(store.database_path)
    questions = TeamKbQuestionStore(store.database_path)
    audit.initialize()
    questions.initialize()
    questions.ask("source", "oc_system", "旧问题", chat_type="group", user_name="张三", now=110)
    audit.save_report({"report_id": "legacy", "items": [
        {"question": "旧问题", "source_ids": ["source"], "suggested_group": "未分组"},
    ]}, now=120)
    client = _client_with(create_admin_app(store, wiki_chat_routing_available=True, team_kb_audit=audit))
    url = "/api/settings/message-routing-groups"
    bad = client.put(url, headers=HEADERS, json={"wiki": ["oc_system系统组"], "operations": []})
    assert bad.status_code == 400
    assert bad.json()["detail"] == "群 ID 与组名之间必须用空格分隔，例如：oc_xxx 战斗组"
    assert store.wiki_group_hints() == {}
    assert audit.workbench_audit_page(group="未分组")["total"] == 1

    payload = {"wiki": ["oc_system 系统组"], "operations": []}
    saved = client.put(url, headers=HEADERS, json=payload)
    assert saved.status_code == 200
    assert saved.json() == {
        "message_routing_groups": {"oc_system": "wiki"},
        "wiki_group_hints": {"oc_system": "系统组"},
        "recomputed_audit_items": 1,
    }
    item, = audit.workbench_audit_page(group="系统组")["items"]
    assert item["suggested_owner"] == "张三"
    assert client.put(url, headers=HEADERS, json=payload).json()["recomputed_audit_items"] == 0


def test_routing_groups_save_survives_recompute_error(tmp_path, monkeypatch):
    from src.team_kb_audit import TeamKbAuditStore

    store = _store(tmp_path)
    audit = TeamKbAuditStore(store.database_path)
    audit.initialize()

    def fail():
        raise RuntimeError("recompute failed")

    monkeypatch.setattr(audit, "recompute_ungrouped_audit_items", fail)
    client = _client_with(create_admin_app(store, wiki_chat_routing_available=True, team_kb_audit=audit))
    saved = client.put("/api/settings/message-routing-groups", headers=HEADERS,
                       json={"wiki": ["oc_system 系统组"], "operations": []})
    assert saved.status_code == 200
    assert saved.json()["recomputed_audit_items"] == 0
    assert store.message_routing_groups() == {"oc_system": "wiki"}
    assert store.wiki_group_hints() == {"oc_system": "系统组"}


