import json
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.access_auth import AccessDenied
from src.admin_app import create_admin_app
from src.execution_report import ExecutionReportStore
from src.gvg_connection import WeeklyGvgScope
from src.ops_config_drafts import DraftConflict, OpsConfigDraftStore, OpsConfigError

CONFIG = Path(__file__).resolve().parents[1] / "config"
EDITOR = "owner@example.test"
CSRF = {"x-admin-request": "1"}


class TestAccessVerifier:
    __test__ = False

    async def verify(self, token):
        claims = {
            "owner": {"email": EDITOR.upper(), "sub": "owner-id"},
            "viewer": {"email": "viewer@example.test", "sub": "viewer-id"},
            "no-subject": {"email": EDITOR},
            "service": {"email": EDITOR, "sub": "service-id", "common_name": "test-service"},
        }
        if token not in claims:
            raise AccessDenied("invalid test token")
        return claims[token]


def _headers(token):
    return {**CSRF, "x-admin-proxy": "cloudflare-access", "cf-access-jwt-assertion": token}


@pytest.fixture
def configuration(tmp_path):
    environment = CONFIG.joinpath("server_environments.json").read_text(encoding="utf-8")
    catalog = CONFIG.joinpath("muliu_script_catalog.md").read_text(encoding="utf-8")
    database = tmp_path / "jobs.sqlite3"
    report = ExecutionReportStore(database)
    report.initialize()
    store = OpsConfigDraftStore(database, environment, catalog)
    store.initialize()
    app = create_admin_app(report, access_verifier=TestAccessVerifier(), ops_config_drafts=store,
                           ops_config_editor_email=EDITOR)
    return TestClient(app, base_url="http://127.0.0.1:8901"), store


def _body(store):
    draft = store.state()["draft"]
    return {"base_revision": draft["revision"], "reason": "both", "environment": draft["environment"],
            "catalog": draft["catalog"]}


def test_shared_admin_guard_allows_loopback_and_verified_access(configuration):
    client, store = configuration
    payload = _body(store)
    assert "运维配置" in client.get("/").text
    assert client.get("/ops-config", headers=_headers("viewer")).status_code == 200
    for headers in (
        {**CSRF, "x-admin-operator": EDITOR},
        {**CSRF, "cf-access-jwt-assertion": "owner"},
        {**_headers("viewer"), "x-admin-operator": EDITOR},
        _headers("no-subject"), _headers("service"),
    ):
        assert client.get("/api/ops-config", headers=headers).json()["can_edit"] is True
        assert client.post("/api/ops-config/preview", json=payload, headers=headers).status_code == 200
    for path in ("servers/publish", "publish", "rollback", "simulate", "preview"):
        for bad in ({**CSRF, "x-admin-proxy": "bogus"}, _headers("invalid"), {},
                    {"x-admin-proxy": "cloudflare-access", "cf-access-jwt-assertion": "viewer"}):
            assert client.post(f"/api/ops-config/{path}", json={}, headers=bad).status_code == 403
    assert client.put("/api/ops-config/draft", json=payload, headers=_headers("invalid")).status_code == 403
    assert client.put("/api/ops-config/draft", json=payload, headers={
        key: value for key, value in _headers("owner").items() if key != "x-admin-request"
    }).status_code == 403
    assert store.state()["history"] == []
    response = client.get("/api/ops-config", headers=_headers("owner"))
    assert response.json()["can_edit"] is True
    assert response.headers["cache-control"] == "no-store"


def test_preview_save_history_and_reject_draft_payload_on_publish(configuration):
    client, store = configuration
    headers = _headers("owner")
    payload = _body(store)
    payload["environment"]["environment_labels"]["weekly"] = "周更测试"
    payload["catalog"]["guide"] += "\n\n草稿说明追加"
    response = client.post("/api/ops-config/preview", json={**payload, "reason": ""}, headers=headers)
    assert response.status_code == 200
    assert any("周更测试" in line for line in response.json()["changes"])
    assert any("草稿说明追加" in line for line in response.json()["changes"])
    assert store.state()["history"] == []

    response = client.put("/api/ops-config/draft", json=payload, headers=headers)
    assert response.json() == {"revision": 1}
    state = client.get("/api/ops-config", headers=headers).json()
    assert state["draft"]["environment"]["environment_labels"]["weekly"] == "周更测试"
    assert state["baseline"]["environment"]["environment_labels"]["weekly"] != "周更测试"
    assert state["history"][0]["editor"].startswith("editor-")
    viewer_state = client.get("/api/ops-config", headers=_headers("viewer"))
    assert EDITOR not in viewer_state.text
    assert "owner-id" not in viewer_state.text
    assert viewer_state.json()["history"][0]["editor"] == state["history"][0]["editor"]
    assert state["history"][0]["reason"] == state["reason_options"]["both"] == "同时调整环境和注册表"
    assert client.get("/api/ops-config/revisions/1", headers=_headers("viewer")).json() == state["draft"]
    assert client.get("/api/ops-config/revisions/2", headers=headers).status_code == 404
    assert client.post("/api/ops-config/publish", json=payload, headers=headers).status_code == 400
    assert client.put("/api/ops-config/draft", json=payload, headers=headers).status_code == 409


@pytest.mark.parametrize("invalid", ["duplicate-id", "invalid-gvg", "duplicate-contract", "missing-reason", "invalid-unicode"])
def test_invalid_drafts_are_not_saved(configuration, invalid):
    _, store = configuration
    payload = _body(store)
    if invalid == "duplicate-id":
        weekly = payload["environment"]["regions"]["cn"]["environments"]["weekly"]
        weekly.append(weekly[0])
    elif invalid == "invalid-gvg":
        payload["environment"]["gvg_clusters"]["weeklygvg"]["number"] = "invalid"
    elif invalid == "duplicate-contract":
        payload["catalog"]["contracts"].append(payload["catalog"]["contracts"][0])
    elif invalid == "missing-reason":
        payload["reason"] = "  "
    else:
        payload["catalog"]["guide"] += "\ud800"
    with pytest.raises(OpsConfigError):
        store.save(payload, editor=EDITOR)
    assert store.state()["history"] == []


def test_reason_rejects_free_text_and_persists_only_the_category(configuration):
    client, store = configuration
    payload = _body(store)
    fixture_value = "Authorization: Bearer sample-test-value"
    for method, route in (("POST", "preview"), ("PUT", "draft")):
        response = client.request(method, f"/api/ops-config/{route}", headers=_headers("owner"),
                                  json={**payload, "reason": fixture_value})
        assert response.status_code == 400
        assert fixture_value not in response.text
    assert store.revision(1) is None
    assert client.put("/api/ops-config/draft", json=payload, headers=_headers("owner")).status_code == 200
    with closing(store._connect()) as connection:
        assert connection.execute("SELECT reason FROM ops_config_drafts").fetchone()[0] == "both"


@pytest.mark.parametrize(("path", "field", "value"), [
    ((), "unsupported", {"sample": "ignored"}),
    (("regions", "cn"), "unsupported", "ignored"),
    (("regions", "cn"), "aliases", [{"sample": "invalid"}]),
    (("environment_labels",), "weekly", {"sample": "invalid"}),
    (("groups",), "unregistered_group", {"name": "分组", "regions": ["cn"],
                                         "environments": ["weekly"], "unsupported": "ignored"}),
    (("gvg_clusters", "devgvg"), "unsupported", "ignored"),
    (("gvg_clusters", "devgvg"), "primary_node", {"sample": "invalid"}),
])
def test_environment_fields_are_validated_before_preview_or_save(configuration, path, field, value):
    client, store = configuration
    payload = _body(store)
    target = payload["environment"]
    for key in path:
        target = target[key]
    target[field] = value
    for method, route in (("POST", "preview"), ("PUT", "draft")):
        response = client.request(method, f"/api/ops-config/{route}", headers=_headers("owner"), json=payload)
        assert response.status_code == 400
        assert "ignored" not in response.text
    assert store.revision(1) is None
    assert store.state()["history"] == []


def test_db_compare_and_swap_with_two_store_instances(tmp_path):
    environment = CONFIG.joinpath("server_environments.json").read_text(encoding="utf-8")
    catalog = CONFIG.joinpath("muliu_script_catalog.md").read_text(encoding="utf-8")
    first, second = (OpsConfigDraftStore(tmp_path / "drafts.sqlite3", environment, catalog) for _ in range(2))
    first.initialize()
    first_edit, second_edit = _body(first), _body(second)
    assert first.save(first_edit, editor=EDITOR) == 1
    with pytest.raises(DraftConflict):
        second.save(second_edit, editor=EDITOR)
    assert second.save(_body(second), editor=EDITOR) == 2
    assert first.revision(1)["environment"] == json.loads(environment)
    assert WeeklyGvgScope.from_data(first.revision(1)["environment"]) == WeeklyGvgScope.load(CONFIG / "server_environments.json")


@pytest.mark.parametrize(("access_configured", "editor"), [
    (True, None), (False, None), (True, [EDITOR]), (False, EDITOR),
    (True, f"{EDITOR},viewer@example.test"), (True, f" {EDITOR.upper()} "),
])
def test_gateway_keeps_serving_with_optional_draft_configuration(monkeypatch, tmp_path, access_configured, editor):
    from src.app import create_app

    admin_apps = []

    class CaptureAdminServer:
        def __init__(self, app, *, port):
            admin_apps.append(app)

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr("src.app.AdminServer", CaptureAdminServer)
    monkeypatch.setattr("src.app.CloudflareAccessVerifier", lambda *_: TestAccessVerifier())
    admin_config = {"enabled": True}
    if editor is not None:
        admin_config["ops_config_editor_email"] = editor
    if access_configured:
        admin_config.update(access_team_domain="test.cloudflareaccess.com", access_aud="test-audience")
    config = tmp_path / "gateway-config.json"
    config.write_text(json.dumps({
        "runtime": {"role": "gateway", "worker_token": "fixture-worker"},
        "feishu": {"app_id": "app", "app_secret": "secret", "verification_token": "verify"},
        "ai": {"provider": "openai_compatible", "base_url": "https://api.example.test/v1", "api_key": "key", "model": "m"},
        "job_queue": {"database_path": str(tmp_path / "jobs.sqlite3")},
        "muliu": {"script_catalog_path": str(CONFIG / "muliu_script_catalog.md")},
        "execution_interpretation": {"server_environments_path": str(CONFIG / "server_environments.json")},
        "admin": admin_config,
    }), encoding="utf-8")

    with TestClient(create_app(config)) as gateway:
        assert gateway.get("/health").json() == {"status": "ok"}
        assert gateway.post("/feishu/events", json={"challenge": "test"}).json() == {"challenge": "test"}
        assert gateway.post("/internal/worker/jobs/claim").status_code == 401
        [admin_app] = admin_apps
        with TestClient(admin_app, base_url="http://127.0.0.1:8901") as admin:
            headers = _headers("owner") if access_configured else CSRF
            home = admin.get("/", headers=headers)
            assert home.status_code == 200
            assert "运维配置" in home.text
            state = admin.get("/api/ops-config", headers=headers).json()
            assert state["can_edit"] is True
            assert state["baseline"]["environment"] == json.loads(
                (CONFIG / "server_environments.json").read_text(encoding="utf-8")
            )
            payload = {**state["baseline"], "base_revision": 0, "reason": "environment"}
            assert admin.put("/api/ops-config/draft", json=payload, headers=headers).status_code == 200
