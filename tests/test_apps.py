"""Watching an app (API Explorer II, the API Manager, the Portal, OBP-OIDC, the Sandbox Populator) through its own /monitoring endpoints."""

from dataclasses import replace

import httpx

from senti.collector import Collector
from senti import config as config_module
from senti.config import Config
from senti.health import health
from senti.sources import source_for
from senti.packs.obp.app_source import ObpAppSource
from senti.kinds import kind_of
from senti.signatures import parse_line, signature_of
from senti.store import Store
from senti.home import in_home

OBP = kind_of("obp-api")


def test_each_instance_has_the_apps_its_app_directory_lists_using_its_settings(config, monkeypatch, app_directories):
    monkeypatch.setenv("SENTINEL_INSTANCES", "local,ogcr")
    monkeypatch.setenv("LOCAL_OBP_BASE_URL", "http://localhost:8080")
    monkeypatch.setenv("OGCR_OBP_BASE_URL", "https://obp.ogcr")
    monkeypatch.setenv("LOCAL_OIDC_CLIENT_ID", "local-client")
    monkeypatch.setenv("OGCR_OIDC_CLIENT_ID", "ogcr-client")
    monkeypatch.setenv("EXPLORER_SOURCE", "/src/explorer")
    monkeypatch.setenv("FRONTEND_SOURCE", "/src/frontend")
    monkeypatch.setenv("OIDC_SOURCE", "/src/oidc")
    monkeypatch.setenv("SENTINEL_TELEMETRY_PREFIXES", "obp.api.")  # OBP-API's: an app does not inherit them
    monkeypatch.setenv("SENTINEL_IGNORE_REGEX", "system/log-cache")
    app_directories["http://localhost:8080"] = {
        "public_obp_api_explorer_url": "http://localhost:5173/", "public_obp_portal_url": "http://localhost:5174",
        "public_obp_oidc_url": "http://localhost:9000",
        "public_obp_sandbox_populator_url": "http://localhost:5178/",
        "public_obp_conformator_url": "http://localhost:5185",
        "public_obp_opey_url": "http://localhost:5000", "public_obp_mcp_url": "http://localhost:9101",
        "public_obp_mcp_internal_url": "http://localhost:9100",
        "public_obp_hola_url": "http://localhost:8087"}  # not an app Senti watches
    app_directories["https://obp.ogcr"] = {"public_obp_api_explorer_url": "https://explorer.ogcr"}
    configs = {c.name: c for c in Config.all_from_env()}
    assert list(configs) == ["local", "local-explorer", "local-portal", "local-oidc", "local-populator", "local-conformator",
                             "local-opey", "local-mcp-oauth", "local-mcp-consent", "ogcr", "ogcr-explorer"]
    assert not configs["local"].is_app and configs["local"].telemetry_prefixes == ["obp.api."]
    explorer, portal, ogcr_explorer = configs["local-explorer"], configs["local-portal"], configs["ogcr-explorer"]
    assert (explorer.parent, explorer.obp_base_url, explorer.monitoring_path) == ("local", "http://localhost:5173", "/api/monitoring")
    assert portal.monitoring_path == "/monitoring" and portal.obp_api_source == "/src/frontend"
    assert explorer.obp_api_source == "/src/explorer" and explorer.oidc_client_id == "local-client"
    assert ogcr_explorer.oidc_client_id == "ogcr-client" and ogcr_explorer.db_path == in_home("sentinel-ogcr-explorer.db")
    assert explorer.telemetry_prefixes == [] and ogcr_explorer.ignore_regex == "monitoring/"
    oidc = configs["local-oidc"]
    assert (oidc.obp_base_url, oidc.monitoring_path, oidc.obp_api_source) == ("http://localhost:9000", "/monitoring", "/src/oidc")
    populator = configs["local-populator"]
    assert (populator.obp_base_url, populator.monitoring_path, populator.obp_api_source) == (
        "http://localhost:5178", "/monitoring", "/src/frontend")
    conformator = configs["local-conformator"]
    assert (conformator.service, conformator.obp_base_url, conformator.folder) == (
        "conformator", "http://localhost:5185", "apps/conformator")
    opey = configs["local-opey"]
    assert (opey.service, opey.kind, opey.obp_base_url, opey.monitoring_path) == (
        "opey-ii", "python", "http://localhost:5000", "/monitoring")
    # OBP-MCP's OAuth and consent mode instances: one service, two instances, each with its own database
    oauth, consent = configs["local-mcp-oauth"], configs["local-mcp-consent"]
    assert (oauth.service, oauth.kind, oauth.obp_base_url) == ("obp-mcp", "python", "http://localhost:9101")
    assert (consent.service, consent.kind, consent.obp_base_url) == ("obp-mcp", "python", "http://localhost:9100")
    assert oauth.db_path != consent.db_path


def test_an_obp_api_elsewhere_listing_an_app_at_localhost_does_not_get_this_machines_app(config, monkeypatch,
                                                                                         app_directories):
    monkeypatch.setenv("SENTINEL_INSTANCES", "k8s")
    monkeypatch.setenv("K8S_OBP_BASE_URL", "https://k8s.example")
    app_directories["https://k8s.example"] = {"public_obp_portal_url": "https://portal.k8s.example",
                                              "public_obp_cohort_url": "http://localhost:5183"}
    assert [c.name for c in Config.all_from_env()] == ["k8s", "k8s-portal"]


def test_apps_found_before_are_kept_when_obp_api_cannot_be_reached(config, monkeypatch, app_directories):
    monkeypatch.setenv("SENTINEL_INSTANCES", "local")
    monkeypatch.setenv("LOCAL_OBP_BASE_URL", "http://localhost:8080")
    app_directories["http://localhost:8080"] = {"public_obp_api_manager_url": "http://localhost:3003"}
    assert [c.name for c in Config.all_from_env()] == ["local", "local-manager"]
    app_directories.clear()  # OBP-API is down at the next start
    monkeypatch.setattr(config_module, "_directories", {})
    assert [c.name for c in Config.all_from_env()] == ["local", "local-manager"]


def test_the_client_reads_the_apps_monitoring_endpoints_with_the_same_token(config):
    app = replace(config, obp_base_url="http://explorer", monitoring_path="/api/monitoring",
                  oidc_issuer="http://oidc", oidc_client_id="id", oidc_client_secret="secret")
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"token_endpoint": "http://oidc/token"})
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.url.path == "/api/monitoring/log-cache/error":
            return httpx.Response(200, json={"entries": [{"level": "ERROR", "message": "boom"}]})
        if request.url.path == "/api/monitoring/telemetry":
            return httpx.Response(200, json={"api_instance_id": "api-explorer-ii_x", "git_commit": "abc", "meters": []})
        return httpx.Response(404)

    client = source_for(app, httpx.Client(transport=httpx.MockTransport(handler)))
    assert client.log_cache("error", 10) == ["boom"]
    assert client.telemetry()["git_commit"] == "abc"
    monitoring = [c for c in calls if c.url.path.startswith("/api/monitoring")]
    assert [c.url.params.get("limit") for c in monitoring] == ["10", None]
    assert all(c.headers["authorization"] == "Bearer tok" for c in monitoring)


class AppClient(ObpAppSource):
    """The obp-app source, answering from memory instead of the app."""

    def log_cache(self, level, limit):
        return ["[2026-10-10T20:16:18.632Z] [ERROR] [Proxy] GET /obp/v6.0.0/banks/gh.29.uk → 500"]

    def telemetry(self):
        return {"api_instance_id": "obp-manager_x", "git_commit": "1a2b3c4",
                "meters": [{"name": "manager.http.requests", "type": "timer", "tags": {"route": "/status"},
                            "measurements": {"count": 3}}]}

    def status_without_token(self, url):
        return 401

    def root(self):
        raise AssertionError("an app has no root endpoint")

    def aggregate_metrics(self, from_ts, to_ts):
        raise AssertionError("an app has no aggregate metrics")

    def declare_platform_app(self):
        raise AssertionError("an app's Scopes are declared by its OBP-API instance's source")


def test_an_app_is_polled_for_logs_and_telemetry_only(config, tmp_path):
    app = replace(config, monitoring_path="/monitoring", telemetry_prefixes=[], ignore_regex="monitoring/")
    store = Store(str(tmp_path / "app.db"))
    Collector(app, store, AppClient(app)).poll_once()
    assert [r["source"] for r in store.db.execute("SELECT source FROM polls ORDER BY id")] == ["log:error", "telemetry"]
    assert store.db.execute("SELECT COUNT(*) FROM telemetry_values").fetchone()[0] == 1
    assert store.db.execute("SELECT git_commit FROM deployments").fetchone()[0] == "1a2b3c4"
    [sig] = store.db.execute("SELECT logger, endpoint FROM signatures").fetchall()
    assert tuple(sig) == ("Proxy", "/obp/v6.0.0/banks/{id}")


def test_an_app_that_cannot_tell_its_commit_records_no_deployment(tmp_path):
    store = Store(str(tmp_path / "app.db"))
    store.record_deployment("unknown")
    store.record_deployment(None)
    assert store.db.execute("SELECT COUNT(*) FROM deployments").fetchone()[0] == 0


def test_javascript_errors_are_recognised():
    for raw, exception in [
        ("Role check: could not ask OBP-API: TypeError: fetch failed\n    at node:internal/deps/undici:13510:13", "TypeError"),
        ("Error fetching resource docs Error: connect ECONNREFUSED 127.0.0.1:8080\n    at TCPConnectWrap", "Error"),
        ("[2026-10-10T20:16:18.632Z] [ERROR] [Opey] OBPAPIError: OBP-20006", "OBPAPIError"),
    ]:
        assert signature_of("error", parse_line(raw, OBP), OBP).exception == exception
    a = signature_of("error", parse_line("TypeError: fetch failed\n    at a (x.js:1:2)", OBP), OBP)
    b = signature_of("error", parse_line("TypeError: fetch failed\n    at b (y.js:9:9)", OBP), OBP)
    assert a.id == b.id  # the stack is not part of the signature


def test_an_app_refusing_for_lack_of_a_role_says_which_scopes_to_grant(config, tmp_path):
    app = replace(config, monitoring_path="/monitoring")
    store = Store(str(tmp_path / "app.db"))
    store.record_poll("log:error", ok=False, error='GET http://manager/monitoring/log-cache/error failed (403): '
                      '{"error":"Requires one of the Roles: CanGetSystemLogCacheError, CanGetSystemLogCacheAll"}')
    [problem] = health(store, app)["problems"]
    assert problem["key"] == "missing-scopes"
    assert "CanGetSystemLogCacheError (or CanGetSystemLogCacheAll)" in problem["action"]


def test_an_app_names_the_setting_its_client_comes_from_and_checks_tokens_with_its_obp_api(config, monkeypatch,
                                                                                           app_directories):
    monkeypatch.setenv("SENTINEL_INSTANCES", "local")
    monkeypatch.setenv("LOCAL_OBP_BASE_URL", "http://localhost:8080")
    monkeypatch.setenv("LOCAL_OIDC_CLIENT_ID", "local-client")
    app_directories["http://localhost:8080"] = {"public_obp_api_explorer_url": "http://localhost:5173",
                                                "public_obp_cohort_url": "http://localhost:5183"}
    configs = {c.name: c for c in Config.all_from_env()}
    assert list(configs) == ["local", "local-explorer", "local-cohort"]
    cohort = configs["local-cohort"]
    assert (cohort.obp_base_url, cohort.monitoring_path, cohort.obp_api_url) == (
        "http://localhost:5183", "/monitoring", "http://localhost:8080")
    assert cohort.oidc_client_setting == "LOCAL_OIDC_CLIENT_ID"
    assert configs["local"].obp_api_url == "http://localhost:8080"
    monkeypatch.setenv("LOCAL_EXPLORER_OIDC_CLIENT_ID", "explorer-client")
    assert Config.from_env("local-explorer").oidc_client_setting == "LOCAL_EXPLORER_OIDC_CLIENT_ID"


REFUSED = ('GET http://explorer/api/monitoring/telemetry failed (403): '
           '{"error":"Requires one of the Roles: CanGetTelemetry"}')


class RefusingAppClient(AppClient):
    """An app that answers 403, and an OBP-API that says what `held` holds."""

    def __init__(self, config, held):
        super().__init__(config)
        self.held, self.asked = held, []

    def log_cache(self, level, limit):
        raise Exception(REFUSED.replace("telemetry", f"log-cache/{level}").replace(
            "CanGetTelemetry", f"CanGetSystemLogCache{level.capitalize()}, CanGetSystemLogCacheAll"))

    def telemetry(self):
        raise Exception(REFUSED)

    def my_role(self, role):
        self.asked.append(role)
        return {"held_by": {"user": False, "consumer": role in self.held},
                "allowed": role in self.held}

    def current_consumer_id(self):
        return "c1"


def app_config(config):
    return replace(config, name="local-explorer", parent="local", monitoring_path="/api/monitoring",
                   oidc_client_setting="LOCAL_OIDC_CLIENT_ID", obp_api_url="http://obp")


def test_when_an_app_refuses_sentinel_obp_api_is_asked_about_each_refused_role(config, tmp_path):
    store = Store(str(tmp_path / "app.db"))
    app = app_config(config)
    client = RefusingAppClient(app, held={"CanGetTelemetry"})
    Collector(app, store, client).poll_once()
    assert sorted(client.asked) == ["CanGetSystemLogCacheAll", "CanGetSystemLogCacheError", "CanGetTelemetry"]
    access = store.get_state("app_access")
    assert access["consumer_id"] == "c1" and access["roles"]["CanGetTelemetry"]["consumer"]
    assert not access["roles"]["CanGetSystemLogCacheAll"]["consumer"]


def test_an_app_refusing_roles_obp_api_allows_is_a_disagreement_not_missing_scopes(config, tmp_path):
    app = app_config(config)
    store = Store(str(tmp_path / "app.db"))
    Collector(app, store, RefusingAppClient(app, held={"CanGetTelemetry"})).poll_once()
    problems = {p["key"]: p for p in health(store, app)["problems"]}
    assert set(problems) == {"missing-scopes", "app-disagrees"}
    disagrees = problems["app-disagrees"]
    assert disagrees["sources"] == ["Telemetry"] and "CanGetTelemetry" in disagrees["action"]
    assert "Upgrade the app or OBP-API" in disagrees["action"] and "Granting Scopes will not help" in disagrees["action"]
    missing = problems["missing-scopes"]
    assert missing["sources"] == ["Error log"]
    assert "CanGetSystemLogCacheError (or CanGetSystemLogCacheAll)" in missing["action"]
    assert "CanGetTelemetry" not in missing["action"]
    # Named by consumer_id and the setting that holds the client, never by the client id
    assert "consumer_id = c1 (the client in LOCAL_OIDC_CLIENT_ID, which local uses too)" in missing["action"]
    assert "LOCAL_EXPLORER_OIDC_CLIENT_ID" not in missing["action"]
