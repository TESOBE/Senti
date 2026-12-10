"""The `monitoring` source: a service on this machine (OBP-Bank-Node) serving its /monitoring endpoints with no sign-in."""

import json
import tomllib
from dataclasses import replace

import httpx
import pytest

from senti.collector import Collector
from senti.config import Config
from senti.model import SetupError, parse
from senti.sources import source_for
from senti.sources.monitoring import MonitoringSource, on_this_machine
from senti.store import Store

SETUP = """
[[service]]
name = "obp-bank-node"
kind = "rust-tracing"
source = "/srv/work/OBP-Bank-Node"
sources = ["monitoring"]

[[environment]]
name = "local"

[[instance]]
id = "bank-node-a-local"
service = "obp-bank-node"
environment = "local"
url = "http://127.0.0.1:18088"
"""

LINE = json.dumps({"timestamp": "2026-12-02T17:46:19.416352Z", "level": "WARN", "target": "obp_bank_node::fx",
                   "fields": {"message": "USD/fiat leg fell back", "currency": "KES"}})


def node(seen: list[httpx.Request]) -> httpx.Client:
    """A Bank Node's monitoring endpoints, noting each request."""

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/monitoring/log-cache/warning":
            return httpx.Response(200, json={"entries": [{"level": "WARNING", "message": LINE, "timestamp": 1}] * 2})
        if request.url.path.startswith("/monitoring/log-cache/"):
            return httpx.Response(200, json={"entries": []})
        if request.url.path == "/monitoring/telemetry":
            return httpx.Response(200, json={"api_instance_id": "obp-bank-node_1", "git_commit": "a" * 40, "meters": [
                {"name": "bank_node.http.requests", "type": "timer", "base_unit": "seconds",
                 "tags": {"method": "GET", "route": "/obp-bank-node/v5.1.0/health", "status": "2xx"},
                 "measurements": {"count": 3, "total_time": 0.3, "max": 0.2}}]})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.Client(transport=httpx.MockTransport(answer))


def test_a_bank_node_is_set_up_with_its_localhost_url_and_no_credentials(tmp_path, monkeypatch, app_directories):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "senti.toml").write_text(SETUP)
    [bank_node] = Config.all_from_env()
    assert (bank_node.name, bank_node.service, bank_node.kind, bank_node.read_from) == (
        "bank-node-a-local", "obp-bank-node", "rust-tracing", ("monitoring",))
    assert bank_node.obp_base_url == "http://127.0.0.1:18088" and not bank_node.oidc_client_id and not bank_node.is_app
    assert isinstance(source_for(bank_node), MonitoringSource)


@pytest.mark.parametrize("url", ["https://bank-node.example.com", "http://10.0.0.5:18088", "http://0.0.0.0:18088"])
def test_a_monitoring_url_off_this_machine_is_refused(url):
    with pytest.raises(SetupError, match="must be on this machine"):
        parse(tomllib.loads(SETUP.replace("http://127.0.0.1:18088", url)))


def test_which_urls_are_on_this_machine():
    assert all(on_this_machine(u) for u in ["http://localhost:1", "http://127.0.0.1:18088", "http://127.1.2.3", "http://[::1]:80"])
    assert not any(on_this_machine(u) for u in ["http://127.example.com", "http://192.168.1.2", "", "http://[::2]"])


def test_the_collector_reads_a_bank_nodes_lines_and_telemetry_without_a_token(config, tmp_path):
    cfg = replace(config, name="bank-node-a-local", service="obp-bank-node", kind="rust-tracing", sources=("monitoring",),
                  obp_base_url="http://127.0.0.1:18088", ignore_regex="", log_levels=["error", "warning"],
                  telemetry_prefixes=["bank_node."])
    seen: list[httpx.Request] = []
    store = Store(str(tmp_path / "bank-node.db"))
    Collector(cfg, store, MonitoringSource(cfg, node(seen))).poll_once()
    assert {r.url.path for r in seen} >= {"/monitoring/log-cache/warning", "/monitoring/log-cache/error", "/monitoring/telemetry"}
    assert not any("authorization" in r.headers for r in seen)
    row = store.db.execute("SELECT logger, template, total_count FROM signatures").fetchone()
    assert tuple(row) == ("obp_bank_node::fx", "USD/fiat leg fell back", 2)
    assert store.db.execute("SELECT git_commit FROM deployments").fetchone()[0] == "a" * 40


def test_a_node_that_does_not_answer_is_a_failed_poll_not_a_crash(config, tmp_path):
    cfg = replace(config, sources=("monitoring",), obp_base_url="http://127.0.0.1:18088", log_levels=["error"])
    broken = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503, text="starting")))
    with pytest.raises(RuntimeError, match=r"failed \(503\)"):
        MonitoringSource(cfg, broken).logs("error", 10)


def test_a_node_that_is_not_running_is_named_with_its_url_and_a_hint(config):
    cfg = replace(config, sources=("monitoring",), obp_base_url="http://127.0.0.1:18089", log_levels=["error"])

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    down = httpx.Client(transport=httpx.MockTransport(refuse))
    with pytest.raises(RuntimeError) as failed:
        MonitoringSource(cfg, down).telemetry()
    message = str(failed.value)
    assert "GET http://127.0.0.1:18089/monitoring/telemetry failed: Connection refused" in message
    assert "Is the service running on this machine?" in message
