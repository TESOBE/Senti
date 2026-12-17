from dataclasses import replace

import httpx

import pytest

from senti import config as config_module
from senti.config import Config


@pytest.fixture(autouse=True)
def senti_home(tmp_path, monkeypatch):
    """Each test has its own Senti folder, as `senti` sets SENTI_HOME for itself and what it starts."""
    monkeypatch.setenv("SENTI_HOME", str(tmp_path))
    monkeypatch.setenv("SENTINEL_FIRST_NUMBER", "1")  # findings and feature requests numbered from 1 (numbers.py)
    return tmp_path


@pytest.fixture(autouse=True)
def app_directories(monkeypatch):
    """No test reaches a real OBP-API: an instance's app directory lists what a test puts here, by its URL."""
    listed: dict[str, dict[str, str]] = {}

    def get(url, timeout):
        base = url.removesuffix("/obp/v6.0.0/app-directory")
        if base not in listed:
            raise httpx.ConnectError("no OBP-API in tests")
        entries = [{"name": k, "value": v} for k, v in listed[base].items()]
        return httpx.Response(200, json={"app_directory": entries}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(config_module, "_directories", {})
    return listed


@pytest.fixture(autouse=True)
def claude_code_available(monkeypatch):
    """Whether this machine has Claude Code does not change a test's problems: tests that need it missing say so."""
    monkeypatch.setattr("senti.health.unavailable_reason", lambda config, scheduled=True: None)
    # Nor does a test ask the real Claude to explain a SonarCloud rule: tests that want an explanation give their own
    monkeypatch.setattr("senti.sonar.ask", lambda config, text, budget, timeout: ("Not asked in tests", None))


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # so no real .env is read
    base = Config.from_env()
    return replace(
        base,
        db_path=str(tmp_path / "sentinel.db"),
        poll_seconds=120,
        log_levels=["error"],
        bucket_minutes=15,
        telemetry_prefixes=["obp.api."],
        ignore_regex="system/log-cache|management/telemetry|management/aggregate-metrics|consumers/current/platform-app",
        min_watch_hours=4,
        digest_size=3,
        max_per_week=10,
        min_priority=1.0,
        snooze_days=7,
    )


@pytest.fixture(autouse=True)
def no_real_replies(monkeypatch):
    """Saving a comment starts Senti's answer: no test runs the real Claude Code for it."""
    monkeypatch.setattr("senti.replies.run_claude", lambda *a, **k: ("not in tests", 0.0, None, None))
