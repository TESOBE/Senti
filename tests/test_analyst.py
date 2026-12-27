import json
import os
import stat
import threading
import time
from dataclasses import replace
from http.client import HTTPConnection

import pytest

from senti.analyst import (AGENT_FILE, CHECK_PROMPT, Analyst, check_claude, claim_run, command, decide,
                                   describe, unavailable_reason)
from senti.kinds import kind_of
from senti.signatures import parse_line, signature_of
from senti.store import Store, now
from senti.web import analysis, make_server

OBP = kind_of("obp-api")

EVENTS = [
    {"type": "system", "subtype": "init"},
    {"type": "system", "subtype": "thinking_tokens"},
    {"type": "system", "subtype": "thinking_tokens"},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                   "input": {"command": "uv run senti status"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": "SECRET LOG TEXT"}]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Nothing worth suggesting."}]}},
    {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.42, "result": "No findings."},
]


@pytest.fixture
def analyst_config(config, tmp_path):
    """A fake `claude` that prints EVENTS as stream-json, an agent file and an OBP-API source directory."""
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(e) for e in EVENTS) + "\n")
    fake = tmp_path / "claude"
    fake.write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path}/args\ncat {tmp_path}/events.jsonl\nexit ${{FAKE_EXIT:-0}}\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    AGENT_FILE.parent.mkdir(parents=True)
    AGENT_FILE.write_text("agent")
    (tmp_path / "OBP-API").mkdir()
    return replace(config, claude_command=str(fake), obp_api_source=str(tmp_path / "OBP-API"),
                   analyse_minutes=60, analyse_min_watch_hours=2, analyse_budget_usd=2, analyse_timeout_minutes=5)


def watch(store: Store, hours: float, poll_seconds=120) -> None:
    ts = now()
    for t in range(ts - int(hours * 3600), ts + 1, poll_seconds):
        store.db.execute("INSERT INTO polls (ts, source, ok) VALUES (?, 'log:error', 1)", (t,))
    store.commit()


def add_signature(store: Store, line: str, ts: int, times=1) -> str:
    sig = signature_of("error", parse_line(line, OBP), OBP)
    for _ in range(times):
        store.record_occurrence(sig, ts, ts - ts % 900, line)
    store.commit()
    return sig.id


def test_waits_for_enough_watching(analyst_config):
    store = Store(analyst_config.db_path)
    watch(store, 1)
    go, reason = decide(store, analyst_config)
    assert not go and reason.startswith("Waiting for data")
    watch(store, 3)
    assert decide(store, analyst_config) == (True, "First analysis")
    store.close()


def test_skips_when_nothing_new(analyst_config):
    store = Store(analyst_config.db_path)
    watch(store, 3)
    add_signature(store, "ERROR c.Foo - old problem", now() - 7200)
    store.db.execute("INSERT INTO analysis_runs (started_at, trigger, status) VALUES (?, 'x', 'done')", (now() - 600,))
    store.commit()
    assert decide(store, analyst_config) == (False, "Nothing new since the last analysis")
    add_signature(store, "ERROR c.Bar - a new problem", now())
    go, reason = decide(store, analyst_config)
    assert go and "1 new problem" in reason
    store.close()


def test_describe_keeps_tool_calls_and_notes_never_results():
    steps = [step for e in EVENTS for step in describe(e)]
    assert ("tool", "Bash: uv run senti status") in steps
    assert ("note", "Nothing worth suggesting.") in steps
    assert not any("SECRET" in text for _, text in steps)


def test_command_limits_tools(analyst_config):
    args = command(analyst_config)
    tools = args[args.index("--allowedTools") + 1 : args.index("--add-dir")]
    # It may write in its own work folder only (held.py): never in another instance's
    assert "Edit(work/default/**)" in tools and "Bash(uv run senti *)" in tools
    assert "Edit(work/**)" not in tools
    assert not any(t in ("Bash", "Edit", "Write") for t in tools)
    assert all(" push" not in t and " commit" not in t for t in tools)
    assert args[args.index("--max-budget-usd") + 1] == "2"


def test_run_records_steps_and_cost(analyst_config):
    run_id = Analyst(analyst_config).run("test")
    store = Store(analyst_config.db_path)
    run = store.db.execute("SELECT * FROM analysis_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["status"] == "done" and run["cost_usd"] == 0.42 and run["result"] == "No findings."
    kinds = [r["kind"] for r in store.db.execute("SELECT kind FROM analysis_steps ORDER BY id")]
    assert kinds == ["thinking", "tool", "note"]  # consecutive thinking events are one step
    view = analysis(store, analyst_config)
    assert view["runs"][0]["steps_total"] == 2 and view["runs"][0]["steps"][1]["text"].startswith("Bash:")
    store.close()


def test_failed_run_is_recorded(analyst_config, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "1")
    run_id = Analyst(analyst_config).run("test")
    store = Store(analyst_config.db_path)
    run = store.db.execute("SELECT * FROM analysis_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["status"] == "failed" and "exited with 1" in run["error"]
    store.close()


def test_one_run_at_a_time(analyst_config):
    store = Store(analyst_config.db_path)
    assert claim_run(store, "first") is not None
    assert claim_run(store, "second") is None  # this process is alive and running one
    store.db.execute("UPDATE analysis_runs SET pid = 999999999")
    store.commit()
    assert claim_run(store, "third") is not None  # the stale one is marked failed
    statuses = [r[0] for r in store.db.execute("SELECT status FROM analysis_runs ORDER BY id")]
    assert statuses == ["failed", "running"]
    store.close()


def test_unavailable_reasons(analyst_config):
    assert unavailable_reason(analyst_config) is None
    assert "Turned off" in unavailable_reason(replace(analyst_config, analyse_minutes=0))
    assert unavailable_reason(replace(analyst_config, analyse_minutes=0), scheduled=False) is None
    assert "not installed" in unavailable_reason(replace(analyst_config, claude_command="no-such-claude-xyz"))
    os.remove(AGENT_FILE)
    assert "not found" in unavailable_reason(analyst_config)


def test_page_starts_a_run_whatever_the_schedule_says(analyst_config):
    server = make_server([analyst_config], "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = HTTPConnection("127.0.0.1", server.server_address[1])
        conn.request("POST", "/api/analysis/run", body="{}", headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        run_id = json.loads(response.read())["run_id"]
        assert response.status == 200
        store = Store(analyst_config.db_path)
        for _ in range(100):
            run = store.db.execute("SELECT * FROM analysis_runs WHERE id = ?", (run_id,)).fetchone()
            if run["status"] != "running":
                break
            time.sleep(0.05)
        assert run["status"] == "done" and run["trigger"].startswith("By hand, from the page: Waiting for data")
        store.close()
    finally:
        server.shutdown()
        server.server_close()


def test_the_claude_check_asks_one_question_with_no_tools(analyst_config, tmp_path):
    result = check_claude(analyst_config)
    assert result["ok"] and result["error"] is None and result["cost_usd"] == 0.42 and result["reply"] == "No findings."
    args = (tmp_path / "args").read_text()
    # The question itself is sent on standard input, never as an argument
    assert CHECK_PROMPT not in args and "--strict-mcp-config" in args and "--allowedTools" not in args


def test_a_prompt_is_sent_on_standard_input_so_it_is_never_read_as_an_option(analyst_config, monkeypatch):
    from senti import analyst
    seen = {}

    class Stop(Exception):
        pass

    def popen(cmd, **kwargs):
        seen.update(cmd=cmd, stdin=kwargs["stdin"])
        raise Stop

    monkeypatch.setattr(analyst.subprocess, "Popen", popen)
    option = "--dangerously-skip-permissions"
    with pytest.raises(Stop):
        analyst.run_claude(analyst.ask_command(analyst_config, option, 1), {}, 1, lambda kind, text: None,
                           threading.Event())
    assert option not in seen["cmd"] and "-p" in seen["cmd"] and seen["stdin"] == analyst.subprocess.PIPE


def test_the_claude_check_says_why_it_failed(analyst_config, monkeypatch):
    missing = check_claude(replace(analyst_config, claude_command="no-such-claude-xyz"))
    assert not missing["ok"] and "not installed" in missing["error"]
    monkeypatch.setenv("FAKE_EXIT", "1")
    assert not check_claude(analyst_config)["ok"]


def test_an_error_claude_code_calls_success_gives_its_reason(analyst_config, tmp_path):
    said = "You've hit your monthly spend limit · your limit resets Dec 31"
    (tmp_path / "events.jsonl").write_text(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": said}) + "\n")
    check = check_claude(analyst_config)
    assert not check["ok"] and check["error"] == f"Claude Code stopped: {said}"


def test_the_page_keeps_the_claude_check_for_every_instance(analyst_config, tmp_path):
    other = replace(analyst_config, name="other", db_path=str(tmp_path / "other.db"))
    server = make_server([analyst_config, other], "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = HTTPConnection("127.0.0.1", server.server_address[1])
        conn.request("POST", "/api/claude-check", body="{}", headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 200 and json.loads(response.read())["ok"]
        for c in (analyst_config, other):
            store = Store(c.db_path)
            assert analysis(store, c)["claude_check"]["ok"]
            store.close()
    finally:
        server.shutdown()
        server.server_close()


def test_an_instance_read_only_from_its_code_is_analysed_without_waiting_for_data(analyst_config):
    code_only = replace(analyst_config, sources=("code",))
    store = Store(code_only.db_path)
    # No logs will ever come, so there is nothing to wait for; the analyst is told to review the code instead
    assert decide(store, code_only) == (True, "First analysis")
    assert decide(store, analyst_config)[1].startswith("Waiting for data")
    store.close()
    prompt = command(code_only)[command(code_only).index("-p") + 1]
    assert "read only from its code" in prompt and "read only from its code" not in command(analyst_config)[2]


def test_every_claude_run_is_told_to_write_in_plain_english(analyst_config, tmp_path):
    check_claude(analyst_config)
    args = (tmp_path / "args").read_text()
    assert "--append-system-prompt" in args and "UK plain English" in args


def test_the_analysts_first_runs_are_spread_over_one_interval(config):
    from senti.analyst import stagger
    hourly = replace(config, analyse_minutes=60)
    # 4 instances: at startup, then 15, 30 and 45 minutes later, so their hourly runs never meet
    assert [stagger(position, 4, hourly) for position in range(4)] == [0, 900, 1800, 2700]
    assert stagger(0, 0, hourly) == 0


def test_only_analysts_that_can_run_take_a_place_in_the_spread(analyst_config):
    from senti.analyst import staggered
    able = [replace(analyst_config, name=f"a{n}") for n in range(3)]
    unable = [replace(analyst_config, name=f"off{n}", obp_api_source="") for n in range(3)]  # no checkout: never scheduled
    assert staggered([unable[0], able[0], unable[1], able[1], unable[2], able[2]]) == {"a0": 0, "a1": 1200, "a2": 2400}


def test_scheduled_analyses_wait_their_turn_the_longest_waiting_first(analyst_config):
    from senti import work
    from senti.analyst import ANALYSIS_WORK, WAIT_WORK, take_turn
    a, b, c = (replace(analyst_config, name=n, analyse_at_once=1) for n in "abc")
    assert take_turn(a) is None  # a place was free: a takes it
    assert "1 analysis is running (at most 1 at once" in take_turn(b)
    assert "1 has waited longer" in take_turn(c)
    work.end(ANALYSIS_WORK, "a")  # a finished
    assert "waited longer" in take_turn(c)  # b has waited longer, so c still waits
    assert take_turn(b) is None and work.get(WAIT_WORK, "b") is None
    work.end(ANALYSIS_WORK, "b")
    assert take_turn(replace(c, analyse_at_once=2)) is None


def test_an_analysis_asked_for_by_hand_never_waits(analyst_config):
    from senti import work
    from senti.analyst import ANALYSIS_WORK, take_turn
    other = replace(analyst_config, name="other", analyse_at_once=1)
    assert take_turn(other) is None  # a scheduled one is running
    store = Store(analyst_config.db_path)
    try:
        watch(store, 3)
    finally:
        store.close()
    analyst = Analyst(analyst_config)
    run_id = analyst.run("By hand")  # runs, though all the places are taken
    assert run_id is not None
    store = Store(analyst_config.db_path)
    try:
        assert store.db.execute("SELECT status FROM analysis_runs WHERE id = ?", (run_id,)).fetchone()[0] == "done"
    finally:
        store.close()
    # it counted while it ran, and gave its place back when done; the scheduled one is still running
    assert work.get(ANALYSIS_WORK, analyst_config.name) is None and work.get(ANALYSIS_WORK, "other") is not None
