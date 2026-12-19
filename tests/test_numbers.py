import sqlite3

from senti import numbers, wanted
from senti.store import Store
from test_fix_rated import finding


def test_findings_and_feature_requests_share_one_set_of_numbers_across_instances(tmp_path, monkeypatch):
    monkeypatch.delenv("SENTINEL_FIRST_NUMBER")  # from 500, as in use
    local, explorer = Store(str(tmp_path / "sentinel-local.db")), Store(str(tmp_path / "sentinel-explorer.db"))
    first = local.upsert_finding(finding("a"))
    second = explorer.upsert_finding(finding("a"))  # the same key on another instance: another number
    local.commit(), explorer.commit()
    assert (first, second) == (500, 501)
    assert local.upsert_finding(finding("a")) == 500  # found again: it keeps its number
    local.close(), explorer.close()


def test_the_numbers_start_above_every_number_in_use(tmp_path, monkeypatch, config):
    monkeypatch.delenv("SENTINEL_FIRST_NUMBER")
    old = sqlite3.connect(tmp_path / "sentinel-old.db")  # numbered before the counter, past 500
    old.execute("CREATE TABLE findings (id INTEGER PRIMARY KEY)")
    old.execute("INSERT INTO findings (id) VALUES (731)")
    old.commit()
    old.close()
    assert wanted.add(config, "Export the findings as CSV") == 732
    assert numbers.take() == 733


def test_feature_requests_and_observations_are_findings_of_their_own_kind(config):
    store = Store(config.db_path)
    observed = store.add_noticed("The accounts page is slow")
    store.commit()
    store.close()
    requested = wanted.add(config, "Export the findings as CSV\nWith a header line")
    store = Store(config.db_path)
    kinds = {r["id"]: (r["kind"], r["status"], r["title"], r["category"]) for r in store.findings(every_kind=True)}
    assert kinds[observed] == ("observation", "suggested", "The accounts page is slow", "observation")
    assert kinds[requested] == ("feature", "suggested", "Export the findings as CSV", "feature request")
    assert store.findings() == []  # never suggested, scored, learnt from or fixed
    store.close()
    wanted.remove(config, requested)
    store = Store(config.db_path)
    assert [r["id"] for r in store.findings(every_kind=True)] == [observed]
    store.close()


def test_fix_this_does_not_apply_to_a_feature_request(config):
    import pytest
    from senti import fixer
    requested = wanted.add(config, "Export the findings as CSV")
    with pytest.raises(ValueError, match="it is built, not fixed"):
        fixer.queue(config, requested)


def test_an_observation_is_fixed_and_answered_like_a_finding(config, monkeypatch):
    from senti import fixer, replies
    monkeypatch.setattr(fixer, "start", lambda config: None)
    store = Store(config.db_path)
    observed = store.add_noticed("The accounts page is slow")
    store.commit()
    row = store.db.execute("SELECT evidence FROM findings WHERE id = ?", (observed,)).fetchone()
    store.close()
    assert row["evidence"].endswith("The accounts page is slow")  # what Fix this and Senti's answers read
    assert fixer.queue(config, observed)["fix_status"] == "queued"
    started = []
    monkeypatch.setattr(replies.threading, "Thread", lambda **k: type("T", (), {"start": lambda self: started.append(k["args"])})())
    assert replies.start(config, observed)["reply_status"] == "running" and started


def test_old_feature_requests_and_observations_get_new_numbers_and_keep_what_points_at_them(tmp_path, monkeypatch):
    path = str(tmp_path / "sentinel-local.db")
    store = Store(path)
    store.upsert_finding(finding("a"))  # finding #1
    store.db.execute("INSERT INTO wanted (id, ts, text) VALUES (1, 5, 'Export the findings')")  # numbered before
    store.db.execute("INSERT INTO wanted_steps (wanted_id, ts, kind, text) VALUES (1, 5, 'tool', 'Edit')")
    store.db.execute("INSERT INTO probes (queued_at, status, wanted_id) VALUES (1, 'missed', 1)")
    store.db.execute("INSERT INTO noticed (id, ts, text) VALUES (1, 6, 'Slow page')")
    store.set_state("resilience-suggested:probe:1", 1)
    store.set_state("resilience-addressed:k", {"kind": "noticed", "id": 1})
    store.db.execute("ALTER TABLE findings DROP COLUMN kind")  # as a database from before kinds
    store.commit()
    store.close()
    store = Store(path)  # migrated on opening
    rows = {r["kind"]: r["id"] for r in store.findings(every_kind=True)}
    assert rows == {"finding": 1, "feature": 2, "observation": 3}
    assert store.db.execute("SELECT wanted_id FROM wanted_steps").fetchone()[0] == 2
    assert store.db.execute("SELECT wanted_id FROM probes").fetchone()[0] == 2
    assert store.db.execute("SELECT id FROM noticed").fetchone()[0] == 3
    assert store.get_state("resilience-suggested:probe:1") == 2
    assert store.get_state("resilience-addressed:k") == {"kind": "noticed", "id": 3}
    store.close()
    assert (tmp_path / "sentinel-local.db.before-kinds.bak").exists()


def test_the_page_shows_a_feature_request_in_to_review_then_queued(config, monkeypatch):
    from senti import fixer, web
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    requested = wanted.add(config, "Export the findings as CSV")
    store = Store(config.db_path)
    observed = store.add_noticed("The accounts page is slow")
    store.commit()
    shown = {f["id"]: f for f in web.findings(store, config)}
    assert (shown[requested]["status"], shown[requested]["fix_status"], shown[requested]["source"]) == ("suggested", None, "feature")
    assert shown[requested]["request"]["state"] == "new"
    assert (shown[observed]["status"], shown[observed]["observation"]["text"]) == ("suggested", "The accounts page is slow")
    store.close()
    wanted.build_it(config, requested)
    store = Store(config.db_path)
    store.answer_noticed(observed, "It reads every account; a finding is raised.")
    store.commit()
    shown = {f["id"]: f for f in web.findings(store, config)}
    assert (shown[requested]["status"], shown[requested]["fix_status"]) == ("suggested", "queued")  # Queued
    assert shown[observed]["status"] == "acted"  # Done: the analyst looked into it
    store.close()


def test_the_page_says_when_a_finding_or_feature_request_was_built_but_not_staged(config):
    from senti import fixer, web
    requested = wanted.add(config, "Export the findings as CSV")
    wanted.record(config, requested, "failed", f"{fixer.NOT_STAGED_TESTS}\nBuilt: a CSV export.\n"
                                               "Tests: did not pass: ExportTest found no header line.")
    store = Store(config.db_path)
    broken = store.upsert_finding(finding("a"))
    other = store.upsert_finding(finding("b"))
    store.db.execute("UPDATE findings SET fix_status = 'failed', fix = ? WHERE id = ?",
                     (f"{fixer.NOT_STAGED_TESTS}\nFixed: it checks the bank.\nTests: did not pass: BankTest failed.", broken))
    store.db.execute("UPDATE findings SET fix_status = 'failed', fix = 'Not fixed: no answer' WHERE id = ?", (other,))
    store.commit()
    shown = {f["id"]: f for f in web.findings(store, config)}
    store.close()
    assert shown[requested]["fix_not_staged"] == {"lead": "Built, but not staged: a test failed.",
                                                  "failed": "ExportTest found no header line.", "rest": "Built: a CSV export."}
    assert shown[broken]["fix_not_staged"]["failed"] == "BankTest failed."
    assert shown[other]["fix_not_staged"] is None  # failed for another reason: the look stays as it was


def serving(config):
    """The page, served on a free port: (port, JSON headers, the server)."""
    from http.server import ThreadingHTTPServer
    import threading
    from senti.web import make_handler
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([config], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return port, {"Content-Type": "application/json", "Host": f"127.0.0.1:{port}"}, httpd


def test_a_feature_requests_buttons_are_a_findings(config, monkeypatch):
    import json as json_module
    from senti import fixer, web
    from test_web import request as http
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    monkeypatch.setattr("senti.web.unavailable_reason", lambda config, scheduled=True: None)
    monkeypatch.setattr("senti.replies.start", lambda config, number: {"reply_status": "running"})  # no real answer
    requested = wanted.add(config, "Export the findings as CSV")
    port, headers, httpd = serving(config)
    try:
        status, data = http(port, "POST", f"/api/findings/{requested}/feedback", {"verdict": "comment", "comment": "Add a header line"}, headers)
        assert status == 200 and json_module.loads(data) == {"ok": True, "reply_status": "running"}  # answered; the build follows it
        status, data = http(port, "POST", f"/api/findings/{requested}/fix", {"tests": False}, headers)  # Fix this without tests
        assert status == 200 and json_module.loads(data)["fix_status"] == "queued"
        shown = next(r for r in wanted.requests(config) if r["id"] == requested)
        assert shown["tests"] == 0 and shown["fix_status"] == "queued"
        status, data = http(port, "POST", f"/api/findings/{requested}/feedback", {"verdict": "dismissed"}, headers)
        assert status == 409  # queued: not removed
        # The finding's To commit buttons act on the request: Move to front here, as it is queued
        status, data = http(port, "POST", f"/api/findings/{requested}/fix/front", {}, headers)
        assert status == 200 and json_module.loads(data) == {"moved": requested}
        store = Store(config.db_path)
        shown = next(f for f in web.findings(store, config) if f["id"] == requested)
        store.close()
        assert (shown["fix_status"], shown["fix_message"], shown["fix_tests"]) == ("queued", "Export the findings as CSV", 0)
        status, data = http(port, "POST", f"/api/findings/{requested}/fix/stage", {}, headers)
        assert status == 409 and "not staged" in json_module.loads(data)["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_remove_from_queue_on_a_feature_request(config, monkeypatch):
    import json as json_module
    from senti import fixer
    from test_web import request as http
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    monkeypatch.setattr("senti.web.unavailable_reason", lambda config, scheduled=True: None)
    requested = wanted.add(config, "Export the findings as CSV")
    port, headers, httpd = serving(config)
    try:
        status, _ = http(port, "POST", f"/api/findings/{requested}/fix", {}, headers)
        assert status == 200
        status, data = http(port, "POST", f"/api/findings/{requested}/feedback", {"verdict": "dismissed"}, headers)
        assert status == 409 and "Remove from queue" in json_module.loads(data)["error"]
        monkeypatch.setattr(fixer, "unavailable_reason", lambda config: "Claude Code is not set up here")
        status, data = http(port, "POST", f"/api/findings/{requested}/fix/unqueue", {}, headers)  # needs no Claude
        assert status == 200 and json_module.loads(data) == {"removed": requested}
        assert wanted.next_request(config) is None
        status, data = http(port, "POST", f"/api/findings/{requested}/fix/unqueue", {}, headers)
        assert status == 409
        status, data = http(port, "POST", f"/api/findings/{requested}/feedback", {"verdict": "dismissed"}, headers)
        assert status == 200 and json_module.loads(data)["removed"] == requested  # now it can be deleted
    finally:
        httpd.shutdown()
        httpd.server_close()
