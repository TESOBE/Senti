import json
import time
import os
import shutil
import subprocess
import threading
from dataclasses import replace
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from senti.store import Store
from senti import web
from senti.web import findings, instance_page, make_handler


def finding(key, priority_inputs=(4, 0.8, 1, "rising")):
    impact, confidence, effort, trend = priority_inputs
    return {
        "key": key, "title": f"Problem {key}", "category": "bug", "signature_ids": ["s1"],
        "evidence": "<img src=x onerror=alert(1)>", "hypothesis": "h", "files": ["a.scala:1"], "suggested_fix": "f",
        "impact": impact, "confidence": confidence, "effort": effort, "trend": trend,
    }


@pytest.fixture
def server(config):
    store = Store(config.db_path)
    store.upsert_finding(finding("one"))
    store.commit()
    store.close()
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([config], allowed))
    port = httpd.server_address[1]
    allowed.update({f"127.0.0.1:{port}", f"localhost:{port}"})
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield port
    httpd.shutdown()
    httpd.server_close()


def request(port, method, path, body=None, headers=None):
    conn = HTTPConnection("127.0.0.1", port)
    conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, data


def test_page_and_findings(server, config):
    status, page = request(server, "GET", instance_page(config))
    assert status == 200 and b"<title>Senti</title>" in page
    status, data = request(server, "GET", "/api/findings")
    items = json.loads(data)
    assert status == 200 and items[0]["key"] == "one" and items[0]["files"] == ["a.scala:1"]
    status, data = request(server, "GET", "/api/overview")
    assert status == 200 and "api_usage" in json.loads(data)
    status, data = request(server, "GET", "/api/source")
    source = json.loads(data)
    assert status == 200 and source["total"] == 0 and source["instances"] == [{"name": "default", "listed_at": None}]
    assert source["scanner"]["on"] is True and source["scanner"]["scans"] == []  # on from the start


def response(port, path):
    conn = HTTPConnection("127.0.0.1", port)
    conn.request("GET", path)
    answer = conn.getresponse()
    answer.read()
    conn.close()
    return answer.status, answer.getheader("Location")


def test_each_instance_has_its_own_pages(server, config):
    # The findings page and each panel page are ui.html, which shows only the part the address names; the other
    # instance pages are their own files
    base = f"/service/{config.service}/instance/{config.name}"
    assert instance_page(config) == f"{base}/findings"
    main = request(server, "GET", f"{base}/findings")[1]
    for page_name in ("watching", "analyst", "source-review", "sonarcloud"):
        status, data = request(server, "GET", f"{base}/{page_name}")
        assert status == 200 and data == main
        assert f"'{page_name}': '".encode() in main or f"{page_name}: '".encode() in main  # in PANEL_PAGES
    assert request(server, "GET", f"{base}/findings/57")[1] == main  # one finding
    for page_name, title in (("goals", b"Goals"), ("features", b"Feature requests"), ("observations", b"Add observation"),
                             ("resilience", b"Resilience"), ("iso27001", b"ISO 27001")):
        status, data = request(server, "GET", f"{base}/{page_name}")
        assert status == 200 and title in data and b'<script src="/addresses.js"></script>' in data
    status, data = request(server, "GET", "/addresses.js")
    assert status == 200 and b"const Addresses" in data
    # The old addresses are gone
    for old in ("/watching", "/goals", "/features", "/make-observation", "/resilience", "/iso27001"):
        assert request(server, "GET", old)[0] == 404


def test_addresses_go_to_the_right_page(server, config):
    base = f"/service/{config.service}/instance/{config.name}"
    # With one instance, Senti's address opens its findings; the grid is still there
    assert response(server, "/") == (302, f"{base}/findings")
    assert request(server, "GET", "/grid")[0] == 200
    # The wrong service for the instance goes to the right one, keeping the page and the finding
    assert response(server, f"/service/Other/instance/{config.name}/findings/57") == (302, f"{base}/findings/57")
    assert response(server, f"/service/Other/instance/{config.name}/goals") == (302, f"{base}/goals")
    # An instance or a service alone opens the findings
    assert response(server, base) == (302, f"{base}/findings")
    assert response(server, f"/service/{config.service}") == (302, f"{base}/findings")
    # What Senti does not have is not found, and says so as a page
    status, data = request(server, "GET", f"/service/{config.service}/instance/nowhere/findings")
    assert status == 404 and b"Senti watches no instance called nowhere." in data
    assert request(server, "GET", f"{base}/nothing")[0] == 404
    assert request(server, "GET", f"{base}/goals/3")[0] == 404  # only a finding has a number in the path
    assert request(server, "GET", "/service/Nobody/changes")[0] == 404
    status, data = request(server, "GET", f"/service/{config.service}/changes")
    assert status == 200 and b"<title>Senti Changes</title>" in data


def test_with_several_instances_senti_opens_the_grid(config):
    other = replace(config, name="other", db_path=str(Path(config.db_path).with_name("other.db")))
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([config, other], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert response(port, "/") == (302, "/grid")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_scan_for_focus_is_on_the_page_and_refused_without_a_sonarcloud_project(server, config):
    assert b'id="sonar-scan"' in request(server, "GET", instance_page(config, "sonarcloud"))[1]
    status, data = request(server, "GET", "/api/sonar-scan")
    assert status == 200 and json.loads(data) == {}  # no scan yet
    status, data = request(server, "POST", "/api/sonar-scan", {}, {"Content-Type": "application/json"})
    assert status == 404 and "has no SonarCloud project" in json.loads(data)["error"]


def test_recheck_states_is_on_the_findings_page_and_says_when_there_is_no_checkout(server, config):
    assert b'id="states-btn"' in request(server, "GET", instance_page(config))[1]
    status, data = request(server, "POST", "/api/recheck-states", {}, {"Content-Type": "application/json"})
    assert status == 200 and json.loads(data)["changed"] == []


def test_allow_and_fix_again_adds_to_may_change_and_puts_the_fix_first(server, config, tmp_path, monkeypatch):
    from senti import fixer
    setup = tmp_path / "allow" / "senti.toml"
    setup.parent.mkdir()
    setup.write_text(f'[[service]]\nname = "{config.service}"\nkind = "obp-api"\n')
    monkeypatch.setenv("SENTI_SETUP", str(setup))
    queued = []
    monkeypatch.setattr(fixer, "queue", lambda c, item_id, tests, first=False: queued.append((item_id, tests, first)) or {"fix_status": "queued", "already": False})
    status, data = request(server, "POST", "/api/findings/1/allow-and-fix", {"paths": ["release_notes.md", "crates/"], "tests": True},
                           {"Content-Type": "application/json"})
    assert status == 200 and json.loads(data)["may_change"] == ["release_notes.md", "crates"]
    assert queued == [(1, True, True)] and 'may_change = ["release_notes.md", "crates"]' in setup.read_text()
    status, data = request(server, "POST", "/api/findings/1/allow-and-fix", {"paths": [".github/workflows/ci.yml"]},
                           {"Content-Type": "application/json"})
    assert status == 400 and "never lets a fix change" in json.loads(data)["error"] and len(queued) == 1


def test_the_grids_focus_for_a_service_is_the_instances_focus(server, config, monkeypatch):
    from senti import fixer
    monkeypatch.setattr(fixer, "start", lambda c: None)
    status, data = request(server, "POST", "/api/fix-queue/focus-service", {"service": config.service, "on": True},
                           {"Content-Type": "application/json"})
    assert status == 200 and json.loads(data) == {"focus": [config.name]}
    assert json.loads(request(server, "GET", "/api/fix-queue/active")[1])["focus"] == [config.name]
    status, data = request(server, "POST", "/api/fix-queue/focus-service", {"service": config.service, "on": False},
                           {"Content-Type": "application/json"})
    assert json.loads(data) == {"focus": []}


def test_the_grid_is_told_which_queue_is_active(server):
    from senti import fixer, work
    status, data = request(server, "GET", "/api/fix-queue/active")
    assert status == 200 and json.loads(data) == {"active": [], "paused": False, "focus": []}
    work.begin(fixer.QUEUE_WORK, "bank-node-a-local", what="finding", id=1380, started=1000, waiting_for=None)
    work.begin(fixer.QUEUE_WORK, "obp-local", what="finding", id=5, started=1000, waiting_for="the work of bank-node-a-local")
    try:
        assert [a["instance"] for a in json.loads(request(server, "GET", "/api/fix-queue/active")[1])["active"]] == ["bank-node-a-local"]
    finally:
        work.end(fixer.QUEUE_WORK, "bank-node-a-local")
        work.end(fixer.QUEUE_WORK, "obp-local")


# The main page's tab and filter code, run in Node against a few findings: from const TABS up to savedFrom
FILTER_FINDINGS = [
    {"id": 1, "source": "code", "status": "suggested", "rating": "urgent"},
    {"id": 2, "source": "code", "status": "dismissed"},
    {"id": 3, "source": "sonarcloud", "status": "fixed", "fix_status": "committed"},
    {"id": 4, "source": "analyst", "status": "accepted", "rating": "urgent"},
    {"id": 5, "source": "code", "status": "open", "fix_status": "failed"},
    {"id": 6, "source": "code", "status": "dismissed", "fix_status": "failed"},
]


def page_filters(script):
    page = (Path(web.__file__).parent / "ui.html").read_text()
    code = page[page.index("const TABS = ["):page.index("function savedFrom()")]
    run = subprocess.run(["node"], input=f"let state = {{}};\nconst FINDINGS = {json.dumps(FILTER_FINDINGS)};\n{code}\n{script}",
                         capture_output=True, text=True, check=True)
    return json.loads(run.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_finished_findings_are_shown_only_with_show_finished_and_follow_from_and_the_rating():
    shown = page_filters("""
const tabs = (s) => { state = { from: null, rating: null, finished: false, ...s };
  return Object.fromEntries(TABS.map(([id]) => [id, FINDINGS.filter((f) => inTab(f, id)).map((f) => f.id)])); };
console.log(JSON.stringify({ off: tabs({}), on: tabs({ finished: true }), code: tabs({ finished: true, from: 'code' }),
  urgent: tabs({ finished: true, rating: 'urgent' }), urgentOff: tabs({ rating: 'urgent' }),
  open: (state = { from: 'analyst', rating: null, finished: false }, showFor(FINDINGS[2])) }));
""")
    # Off: committed, done and dismissed findings are in no tab at all
    assert {tab: ids for tab, ids in shown["off"].items() if ids} == {"review": [1], "failed": [5]}
    # On: each finished one is in its own tab, the committed one whatever its status
    assert shown["on"]["committed"] == [3] and shown["on"]["done"] == [4] and shown["on"]["dismissed"] == [2, 6]
    # From and the rating apply to the finished tabs too
    assert shown["code"]["dismissed"] == [2, 6] and shown["code"]["committed"] == []
    assert shown["urgent"]["done"] == [4] and shown["urgent"]["review"] == [1] and shown["urgent"]["dismissed"] == []
    assert shown["urgentOff"]["done"] == []
    # Opening a finished finding turns Show finished on, opens its tab and drops a From that hides it
    assert shown["open"] == {"from": None, "rating": None, "finished": True, "tab": "committed"}


def test_the_page_offers_show_finished_and_no_fix_committed_source(server):
    page = request(server, "GET", "/grid")[1].decode()
    assert "'Show finished'" in page and 'id="ratings"' in page
    assert "'Fix committed', '" not in page and "Snoozed by you" not in page


def test_the_fixed_page_is_served(server):
    status, page = request(server, "GET", "/fixed")
    assert status == 200 and b"<title>Senti Fixed</title>" in page


def test_the_setup_page_shows_services_instances_and_claude_code_without_secrets(server, config):
    status, page = request(server, "GET", "/setup")
    assert status == 200 and b"<title>Senti Setup</title>" in page
    status, data = request(server, "GET", "/api/setup")
    setup = json.loads(data)
    assert status == 200 and setup["claude"]["command"] == config.claude_command
    assert [s["name"] for s in setup["services"]] == [config.service]
    assert setup["services"][0]["instances"] == [config.name] and "fix_unavailable" in setup["services"][0]
    instance = setup["instances"][0]
    assert instance["name"] == config.name and instance["oidc_client_setting"] == config.oidc_client_setting
    assert all(p["title"] for p in instance["problems"]) and instance["connected"] is False  # never polled
    # The client's id and secret are never on the page, only the name of the setting that holds them
    for secret in (config.oidc_client_id, config.oidc_client_secret):
        assert not secret or secret not in data.decode()


def test_help_reads_the_glossary_item_from_obp_api(server, config, monkeypatch):
    status, page = request(server, "GET", "/help")
    assert status == 200 and b"<title>Senti Help</title>" in page
    asked = []

    class Answer:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps({"description": {"html": "<h1>OBP-Sentinel</h1>"}}).encode()

    monkeypatch.setattr(web.urllib.request, "urlopen", lambda url, timeout: asked.append(url) or Answer())
    status, data = request(server, "GET", "/api/help")
    assert json.loads(data)["html"] == "<h1>OBP-Sentinel</h1>"
    assert asked == [config.obp_base_url + "/obp/v7.0.0/api/glossary/OBP-Sentinel"]
    monkeypatch.setattr(web.urllib.request, "urlopen", lambda url, timeout: (_ for _ in ()).throw(OSError("refused")))
    assert json.loads(request(server, "GET", "/api/help")[1])["error"] == "refused"


def test_feedback_is_recorded(server, config):
    status, _ = request(server, "POST", "/api/findings/1/feedback", {"verdict": "later", "comment": "next sprint"},
                        {"Content-Type": "application/json"})
    assert status == 200
    store = Store(config.db_path)
    f = store.findings()[0]
    assert f["status"] == "later" and f["snoozed_until"]
    assert store.db.execute("SELECT comment FROM feedback").fetchone()[0] == "next sprint"
    store.close()


def test_bad_feedback_is_refused(server):
    json_headers = {"Content-Type": "application/json"}
    assert request(server, "POST", "/api/findings/1/feedback", {"verdict": "maybe"}, json_headers)[0] == 400
    assert request(server, "POST", "/api/findings/99/feedback", {"verdict": "fixed"}, json_headers)[0] == 404
    # A form post (what another site could send without a preflight) is refused
    assert request(server, "POST", "/api/findings/1/feedback", {"verdict": "fixed"},
                   {"Content-Type": "text/plain"})[0] == 415


def test_other_hosts_and_origins_are_refused(server):
    assert request(server, "GET", "/api/findings", headers={"Host": "evil.example:80"})[0] == 403
    assert request(server, "POST", "/api/findings/1/feedback", {"verdict": "dismissed"},
                   {"Content-Type": "application/json", "Origin": "https://evil.example"})[0] == 403
    assert request(server, "GET", "/api/findings", headers={"Origin": f"http://localhost:{server}"})[0] == 200


def test_activity_reports_each_source_and_buckets(server, config):
    store = Store(config.db_path)
    store.record_poll("log:error", ok=True, fetched=5, new=2)
    store.record_poll("metrics", ok=False, error="403 CanReadAggregateMetrics")
    store.commit()
    store.close()
    status, data = request(server, "GET", "/api/activity")
    a = json.loads(data)
    assert status == 200
    by_source = {s["source"]: s for s in a["sources"]}
    assert by_source["log:error"]["new"] == 2 and by_source["log:error"]["failed_last_hour"] == 0
    assert by_source["metrics"]["ok"] == 0 and by_source["metrics"]["last_ok"] is None
    assert len(a["buckets"]) == 6 * 60 // config.bucket_minutes


def test_analysis_cannot_be_started_without_the_analyst(server):
    # No agent file or OBP-API source here, so the page says why instead of starting a run
    status, data = request(server, "POST", "/api/analysis/run", {}, {"Content-Type": "application/json"})
    assert status == 409 and "not" in json.loads(data)["error"]
    assert json.loads(request(server, "GET", "/api/analysis")[1])["by_hand_unavailable"]


def test_evidence_commits_get_date_and_author(config, tmp_path):
    repo = tmp_path / "OBP-API"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=Ada Dev", "-c", "user.email=ada@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    # A fixed committer date too, so the hash is always the same (one with only digits is not taken for a commit)
    # Without the machine's GIT_AUTHOR_NAME and the like, which would win over user.name
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x", "--date", "@1791201600 +0000"], check=True,
                   env={**env, "GIT_COMMITTER_DATE": "@1791201600 +0000"})
    sha = subprocess.run([*git, "rev-parse", "--short=8", "HEAD"], capture_output=True, text=True).stdout.strip()
    store = Store(config.db_path)
    store.upsert_finding({**finding("one"), "evidence": f"Signature 3d4b07fc4b73 survived commits {sha} and abcdef12"})
    items = findings(store, replace(config, obp_api_source=str(repo)))
    store.close()
    assert items[0]["evidence_commits"] == {sha: {"ts": 1791201600, "author": "Ada Dev"}}


def test_some_action_taken_is_recorded_and_not_suggested_again(server, config):
    from senti.digest import eligible_findings

    status, _ = request(server, "POST", "/api/findings/1/feedback", {"verdict": "acted", "comment": "added a cap"},
                        {"Content-Type": "application/json"})
    assert status == 200
    store = Store(config.db_path)
    assert store.findings()[0]["status"] == "acted" and not eligible_findings(store, config)
    store.close()


def test_each_instance_has_its_own_findings(config, tmp_path):
    other = replace(config, name="staging", db_path=str(tmp_path / "staging.db"))
    store = Store(other.db_path)
    store.upsert_finding(finding("staging-only"))
    store.commit()
    store.close()
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([config, other], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert [i["name"] for i in json.loads(request(port, "GET", "/api/instances")[1])] == [config.name, "staging"]
        assert json.loads(request(port, "GET", "/api/findings")[1]) == []  # the first instance by default
        status, data = request(port, "GET", "/api/findings?instance=staging")
        assert status == 200 and json.loads(data)[0]["key"] == "staging-only"
        assert request(port, "GET", "/api/findings?instance=nope")[0] == 404
        status, _ = request(port, "POST", "/api/findings/1/feedback?instance=staging", {"verdict": "fixed"},
                            {"Content-Type": "application/json"})
        assert status == 200
        store = Store(other.db_path)
        assert store.findings()[0]["status"] == "fixed"
        store.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def until_commit_known(port: int) -> dict:
    """The instance as /api/instances shows it, once the background lookup of its commit has finished."""
    for _ in range(100):
        status, data = request(port, "GET", "/api/instances")
        [instance] = json.loads(data)
        assert status == 200
        if instance["commit"]["commit_ts"] is not None:
            return instance
        time.sleep(0.05)
    raise AssertionError("The commit's date was never found")


def test_the_page_does_not_wait_for_github_and_asks_it_again_only_later(server, config, monkeypatch):
    from senti import web

    asked = []
    def slow_refusal(repo, sha):
        asked.append(sha)
        time.sleep(2)  # GitHub slow, then refusing: rate limited
        return None
    monkeypatch.setattr(web, "github_commit_info", slow_refusal)
    store = Store(config.db_path)
    store.record_deployment("def5678")
    store.commit()
    store.close()
    started = time.monotonic()
    status, data = request(server, "GET", "/api/instances")
    assert status == 200 and json.loads(data)[0]["commit"]["git_commit"] == "def5678"
    assert time.monotonic() - started < 1  # answered with what is known, without the date
    for _ in range(3):
        request(server, "GET", "/api/instances")
    time.sleep(2.2)
    request(server, "GET", "/api/instances")
    assert asked == ["def5678"]  # once, not once per request: the refusal is kept for a while


def test_instances_show_running_commit_age_and_problems(server, config, monkeypatch):
    from senti import web

    monkeypatch.setattr(web, "github_commit_info", lambda repo, sha: {"ts": 1791000000, "author": "A"} if sha == "abc1234" else None)
    store = Store(config.db_path)
    store.record_deployment("abc1234")
    store.record_poll("log:error", ok=False, error='GET http://x/obp/v5.1.0/system/log-cache/error failed (401): {"code":401}')
    store.commit()
    store.close()
    instance = until_commit_known(server)
    assert instance["commit"]["commit_ts"] == 1791000000 and instance["problems"] == 1
    status, data = request(server, "GET", "/api/health")
    assert status == 200 and json.loads(data)["problems"][0]["key"] == "token-rejected"


def test_feedback_given_on_the_page_can_be_undone(config):
    from senti.store import Store
    store = Store(config.db_path)
    fid = store.upsert_finding({"key": "k", "title": "t", "category": "bug", "signature_ids": [], "evidence": "e",
                                "hypothesis": "h", "files": [], "suggested_fix": "f", "impact": 1, "confidence": 0.5,
                                "effort": 1, "trend": "new"})
    store.add_feedback(fid, "fixed", None, 7)
    assert store.db.execute("SELECT status FROM findings WHERE id = ?", (fid,)).fetchone()[0] == "fixed"
    assert store.undo_feedback(fid) == "fixed"
    assert store.db.execute("SELECT status FROM findings WHERE id = ?", (fid,)).fetchone()[0] == "open"
    assert store.db.execute("SELECT COUNT(*) FROM feedback WHERE finding_id = ?", (fid,)).fetchone()[0] == 0
    store.add_feedback(fid, "fixed", "Fix this: committed abc on develop: x", 7)  # recorded by Senti: not undone
    import pytest
    with pytest.raises(ValueError):
        store.undo_feedback(fid)
    store.close()


def test_responses_change_the_order_until_forgotten(server, config):
    from senti import preferences
    preferences.clear()
    json_headers = {"Content-Type": "application/json"}
    store = Store(config.db_path)
    for key in ("b", "c", "d"):
        store.add_feedback(store.upsert_finding(finding(key)), "relevant", None, 7)
    store.commit()
    store.close()
    learned = json.loads(request(server, "GET", "/api/preferences")[1])
    assert learned["categories"]["bug"] == {"acted": 3, "urgent": 0, "dismissed": 0, "weight": 1.3}
    assert learned["high_impact"] == preferences.HIGH_IMPACT
    one = next(f for f in json.loads(request(server, "GET", "/api/findings")[1]) if f["key"] == "one")
    assert one["rank"] == round(one["priority"] * 1.3, 3)
    status, data = request(server, "POST", "/api/preferences/forget", {}, json_headers)
    assert status == 200 and json.loads(data)["categories"] == {}
    one = next(f for f in json.loads(request(server, "GET", "/api/findings")[1]) if f["key"] == "one")
    assert one["rank"] == one["priority"]


def test_urgent_puts_the_finding_at_the_head_of_the_fix_queue(server, config, monkeypatch):
    from senti import fixer
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    monkeypatch.setattr(web, "unavailable_reason", lambda config, scheduled=True: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    json_headers = {"Content-Type": "application/json"}
    status, data = request(server, "POST", "/api/findings/1/feedback", {"verdict": "urgent"}, json_headers)
    assert status == 200 and json.loads(data) == {"ok": True, "fix_status": "queued", "already": False}
    store = Store(config.db_path)
    f = store.findings()[0]
    assert (f["status"], f["fix_status"]) == ("open", "queued") and f["fix_front"]  # at the front of the queue
    store.close()


def test_urgent_says_why_it_was_not_queued(server, config, monkeypatch):
    from senti import fixer
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: "No OBP-API checkout")
    status, data = request(server, "POST", "/api/findings/1/feedback", {"verdict": "urgent"},
                           {"Content-Type": "application/json"})
    assert json.loads(data) == {"ok": True, "not_queued": "No OBP-API checkout"}


def test_findings_carry_the_latest_rating_for_the_pressed_button(server, config):
    json_headers = {"Content-Type": "application/json"}
    rating = lambda: json.loads(request(server, "GET", "/api/findings")[1])[0]["rating"]
    assert rating() is None
    request(server, "POST", "/api/findings/1/feedback", {"verdict": "important"}, json_headers)
    request(server, "POST", "/api/findings/1/feedback", {"verdict": "comment", "comment": "soon"}, json_headers)
    assert rating() == "important"  # a comment leaves the rating as it was
    request(server, "POST", "/api/findings/1/feedback", {"verdict": "later"}, json_headers)
    assert rating() == "later"


def test_fix_the_rated_findings_from_the_page(server, config, monkeypatch):
    from senti import fixer
    json_headers = {"Content-Type": "application/json"}
    request(server, "POST", "/api/findings/1/feedback", {"verdict": "relevant"}, json_headers)
    assert json.loads(request(server, "GET", "/api/findings")[1])[0]["to_fix"] is True
    status, data = request(server, "POST", "/api/fix-queue/fix-all-rated", {}, json_headers)
    assert status == 400  # which rating is missing
    status, data = request(server, "POST", "/api/fix-queue/fix-all-rated", {"rating": "relevant", "tests": "no"}, json_headers)
    assert status == 400  # tests must be true or false
    status, data = request(server, "POST", "/api/fix-queue/fix-all-rated", {"rating": "relevant"}, json_headers)
    assert status == 409 and "its source in senti.toml" in json.loads(data)["error"]  # no OBP-API checkout in tests
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    monkeypatch.setattr(web, "unavailable_reason", lambda config, scheduled=True: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    status, data = request(server, "POST", "/api/fix-queue/fix-all-rated", {"rating": "urgent"}, json_headers)
    assert status == 200 and json.loads(data) == {"queued": 0}  # it is rated Relevant
    status, data = request(server, "POST", "/api/fix-queue/fix-all-rated", {"rating": "relevant"}, json_headers)
    assert status == 200 and json.loads(data) == {"queued": 1}
    item = json.loads(request(server, "GET", "/api/findings")[1])[0]
    assert (item["fix_status"], item["to_fix"]) == ("queued", False)
    assert item["source"] == "analyst"  # the page's From filter
    status, data = request(server, "POST", "/api/fix-queue/fix-all-rated", {"source": "elsewhere"}, json_headers)
    assert status == 400
    status, data = request(server, "POST", "/api/fix-queue/fix-all-rated", {"source": "sonarcloud"}, json_headers)
    assert status == 200 and json.loads(data) == {"queued": 0}  # Fix all from: none from SonarCloud here


def serving(configs):
    """A server for these instances; returns its port and a function that stops it."""
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(configs, allowed))
    port = httpd.server_address[1]
    allowed.update({f"127.0.0.1:{port}", f"localhost:{port}"})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return port, lambda: (httpd.shutdown(), httpd.server_close())


def test_each_instance_says_its_service_environment_and_findings_to_review(config, tmp_path):
    store = Store(config.db_path)
    suggested = store.upsert_finding(finding("one"))
    store.upsert_finding(finding("two"))  # not suggested yet
    store.db.execute("UPDATE findings SET status = 'suggested' WHERE id = ?", (suggested,))
    store.commit()
    store.close()
    prod = replace(config, name="prod", environment="production", db_path=str(tmp_path / "prod.db"))
    portal = replace(config, name="local-portal", parent="default", service="portal", kind="sveltekit",
                     monitoring_path="/monitoring", db_path=str(tmp_path / "portal.db"))
    port, stop = serving([prod, config, portal])
    try:
        instances = {i["name"]: i for i in json.loads(request(port, "GET", "/api/instances")[1])}
    finally:
        stop()
    assert (instances["default"]["service"], instances["default"]["environment"], instances["default"]["to_review"]) == (
        "obp-api", "default", 1)
    assert (instances["local-portal"]["service"], instances["local-portal"]["kind"]) == ("portal", "sveltekit")
    # environments in the order the instances come, without senti.toml
    assert (instances["prod"]["environment_rank"], instances["default"]["environment_rank"]) == (0, 1)
    assert instances["prod"]["to_review"] == 0


def test_the_help_page_shows_no_glossary_item_without_obp_api(config):
    port, stop = serving([replace(config, name="site", service="site", kind="sveltekit")])
    try:
        assert json.loads(request(port, "GET", "/api/help")[1]) == {"none": True}
    finally:
        stop()


def test_alive_and_health_answer_whatever_the_host(server):
    pod_address = {"Host": "10.0.0.5:8765"}  # what a Kubernetes probe sends: not a host the page is served at
    status, body = request(server, "GET", "/alive", headers=pod_address)
    assert status == 200 and body == b"true"
    status, body = request(server, "GET", "/health", headers=pod_address)
    assert status == 200 and json.loads(body) == {"status": "ok"}


def test_status_checks_the_databases_and_answers_json_when_asked(server, config):
    status, body = request(server, "GET", "/status", headers={"Accept": "application/json"})
    data = json.loads(body)
    assert status == 200 and data["status"] == "ok"
    assert data["checks"] == {"databases": {config.name: "ok"}, "source_database": "ok"}
    status, page = request(server, "GET", "/status", headers={"Accept": "text/html"})
    assert status == 200 and b"<title>Senti - Status</title>" in page


def test_status_is_503_when_a_database_cannot_be_read(config, tmp_path):
    missing = replace(config, db_path=str(tmp_path / "missing" / "sentinel.db"))
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([missing], allowed))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, body = request(httpd.server_address[1], "GET", "/status", headers={"Accept": "application/json"})
        data = json.loads(body)
        assert status == 503 and data["status"] == "degraded"
        assert data["checks"]["databases"] == {config.name: "fail"}
    finally:
        httpd.shutdown()
        httpd.server_close()



def test_a_browser_that_went_away_before_the_answer_is_not_an_error(config):
    class Gone:
        def write(self, data):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            pass

    handler_class = make_handler([config], set())
    handler = handler_class.__new__(handler_class)
    handler.request_version, handler.requestline, handler.command, handler.path = "HTTP/1.1", "GET /api/source HTTP/1.1", "GET", "/api/source"
    handler.client_address, handler.wfile = ("127.0.0.1", 1), Gone()
    handler._json(200, {"answer": "nobody reads it"})  # no BrokenPipeError: the browser left, nothing more to do


def test_the_queue_is_paused_and_resumed_from_the_page(server, config, monkeypatch):
    from senti import fixer
    json_headers = {"Content-Type": "application/json"}
    monkeypatch.setattr(fixer, "start", lambda config: None)
    paused = lambda: json.loads(request(server, "GET", "/api/overview")[1])["fix_paused"]
    assert paused() is False
    status, data = request(server, "POST", "/api/fix-queue/pause", {}, json_headers)
    assert status == 200 and json.loads(data) == {"paused": True} and paused() is True
    status, data = request(server, "POST", "/api/fix-queue/resume", {}, json_headers)
    assert status == 200 and json.loads(data) == {"paused": False} and paused() is False


def test_the_page_answers_while_senti_is_still_starting_the_rest(config, monkeypatch):
    from senti import cli, fixer
    resumed = threading.Event()
    # Putting a queue back as it was, and scheduling the analysts, can be slow: the page does not wait for either
    monkeypatch.setattr(fixer, "resume", lambda c: resumed.wait(30))
    scheduled = []
    monkeypatch.setattr(cli, "start_scheduler", lambda c, delay, analyst: scheduled.append(analyst) or resumed.wait(30))
    analysts = cli.analysts_for([config])
    cli.schedule_analysts(type("Args", (), {"no_analyst": False})(), [config], analysts)
    server = web.make_server([config], "127.0.0.1", 0, analysts=analysts)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        connection.request("GET", "/grid")
        assert connection.getresponse().status == 200
        # The schedule is started on the analyst the page holds, so the page's runs and the scheduled ones are one
        assert scheduled == [analysts[config.name]]
    finally:
        resumed.set()
        server.shutdown()
        server.server_close()


def test_a_slow_answer_is_logged_with_its_path_and_time(server, monkeypatch, caplog):
    from senti import web

    monkeypatch.setattr(web, "SLOW_REQUEST_SECONDS", 0)  # every answer counts as slow
    with caplog.at_level("WARNING", logger="senti.web"):
        request(server, "GET", "/api/findings?instance=nowhere")
    assert any("seconds for the answer to GET /api/findings." in r.getMessage() for r in caplog.records)


def test_an_error_while_answering_is_sent_to_the_page_and_logged(server, monkeypatch, caplog):
    from senti import web

    def broken(store, config):
        raise TypeError("a finding the page cannot show")
    monkeypatch.setattr(web, "findings", broken)
    with caplog.at_level("ERROR", logger="senti.web"):
        status, data = request(server, "GET", "/api/findings")
    assert status == 500 and "TypeError: a finding the page cannot show" in json.loads(data)["error"]
    assert any(r.exc_info for r in caplog.records)  # the traceback is in the log
