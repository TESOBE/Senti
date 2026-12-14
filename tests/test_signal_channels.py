import json
import threading

import httpx
import pytest

from senti.packs.obp import signal_channels as sc
from senti.model import SetupError, parse
from senti.store import Store
from test_recheck import finding

PEER = "hongwei-user-id"
ME = "simon-senti-user-id"
SIGNAL = """
[signal]
url = "https://obp.example.com"
credentials = "SIGNAL_OIDC"
name = "Simon's Senti"

[[signal.peer]]
name = "Hongwei"
user_id = "hongwei-user-id"
"""


@pytest.fixture
def signal_on(senti_home, monkeypatch):
    (senti_home / "senti.toml").write_text(SIGNAL)
    for key, value in (("ISSUER", "https://oidc.example.com"), ("CLIENT_ID", "the-client"), ("CLIENT_SECRET", "the-secret")):
        monkeypatch.setenv(f"SIGNAL_OIDC_{key}", value)
    return sc.settings()


class FakeOBP:
    """OBP-OIDC and an OBP-API's Signal channels: what Senti sends, and messages waiting to be read."""

    def __init__(self, waiting=()):
        self.waiting, self.published, self.registered = list(waiting), [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": "https://oidc.example.com", "token_endpoint": "https://oidc.example.com/token",
                                             "registration_endpoint": "https://oidc.example.com/register"})
        if path == "/token":
            assert b"client_secret=the-secret" in request.content
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        if path == "/register":
            self.registered.append(json.loads(request.content))
            return httpx.Response(201, json={"client_id": "new-client", "client_secret": "new-secret"})
        if path == "/obp/v5.1.0/well-known":
            return httpx.Response(200, json={"well_known_uris": [{"provider": "obp-oidc", "url": "https://oidc.example.com/.well-known/openid-configuration"}]})
        assert request.headers["Authorization"] == "Bearer t"
        if path == "/obp/v5.1.0/users/current":
            return httpx.Response(200, json={"user_id": ME})
        if path == "/obp/v6.0.0/signal-channels/senti/messages" and request.method == "POST":
            self.published.append(json.loads(request.content))
            return httpx.Response(201, json={"sequence": 1})
        if path == "/obp/v6.0.0/signal-channels/senti/messages":
            after = int(request.url.params["after_sequence"])
            messages = [m for m in self.waiting if m["sequence"] > after]
            return httpx.Response(200, json={"messages": messages, "has_more": False,
                                             "next_after_sequence": max([after] + [m["sequence"] for m in messages])})
        return httpx.Response(404, json={"error": path})


def client(signal, fake):
    return sc.Client(signal, httpx.Client(transport=httpx.MockTransport(fake)))


def status_message(sequence, sender, to, title="Make sure that Get Accounts checks the bank", files=("obp-api/src/A.scala",)):
    payload = {"agent_name": "Hongwei's Senti", "text": "Working on one thing. <script>", "from_user_id": sender,
               "senti": {"version": 1, "sent_at": 1, "working_on": [
                   {"kind": "finding", "service": "obp-api", "title": title, "key": "accounts-bank", "files": list(files),
                    "state": "running", "since": 1, "extra": "dropped"}], "committed": []}}
    return {"sequence": sequence, "sender_user_id": sender, "to_user_id": to, "payload": payload}


def test_signal_is_optional_and_checked_in_senti_toml():
    assert parse({}).signal is None
    signal = parse(json.loads(json.dumps({"signal": {"url": "https://obp.example.com/", "credentials": "SIGNAL_OIDC", "name": "Mine",
                                                     "peer": [{"name": "Hongwei", "user_id": "u1"}]}}))).signal
    assert (signal.url, signal.channel, signal.peers[0].user_id) == ("https://obp.example.com", "senti", "u1")
    with pytest.raises(SetupError, match="credentials"):
        parse({"signal": {"url": "https://x", "credentials": "lower", "name": "n"}})
    with pytest.raises(SetupError, match="channel"):
        parse({"signal": {"url": "https://x", "credentials": "A", "name": "n", "channel": "no spaces"}})


def test_without_signal_nothing_runs_and_nothing_is_written(senti_home):
    stopped = threading.Event()
    sc.watch_forever([], stopped)  # returns at once
    assert sc.page_status() == {"on": False} and sc.claims() == []
    assert not (senti_home / sc.DB).exists()


def test_the_status_says_what_is_being_fixed_and_built_with_security_titles_marked_sensitive(config, signal_on):
    store = Store(config.db_path)
    open_one = finding(store)
    store.db.execute("UPDATE findings SET fix_status = 'running', fix_at = 5, files = '[\"obp-api/src/A.scala:12\"]' WHERE id = ?", (open_one,))
    store.db.execute("INSERT INTO findings (key, title, category, signature_ids, evidence, hypothesis, files, suggested_fix, impact, "
                     "confidence, effort, trend, priority, status, created_at, updated_at, fix_status, fix, fix_at) "
                     "VALUES ('sql', 'SQL injection in getCustomer', 'security', '[]', '', '', '[\"B.scala\"]', '', 5, 1, 1, 'new', 5, 'open', 1, 1, "
                     "'committed', 'abc1234 on develop: Fix: Make sure that', strftime('%s','now'))")
    store.commit()
    store.close()
    status = sc.status_now([config])
    assert status["working_on"] == [{"kind": "finding", "service": config.service, "title": "t", "key": "k",
                                     "files": ["obp-api/src/A.scala"], "state": "running", "since": 5}]
    [done] = status["committed"]
    assert done["title"] == "***** Security: SQL injection in getCustomer *****" and done["commit"] == "abc1234"


def test_a_round_reads_only_peers_private_messages_and_sends_the_status_when_it_changed(config, signal_on):
    fake = FakeOBP([status_message(1, PEER, ME), status_message(2, "someone-else", ME), status_message(3, PEER, None),
                    {"sequence": 4, "sender_user_id": PEER, "to_user_id": ME, "payload": "not a status"}])
    c = client(signal_on, fake)
    assert sc.check([config], c) == {"me": ME, "heard": 1, "sent": True}
    [sent] = fake.published
    assert sent["to_user_id"] == PEER and sent["message_type"] == "status"
    assert sent["payload"]["agent_name"] == "Simon's Senti" and sent["payload"]["from_user_id"] == ME
    assert sc.check([config], c)["sent"] is False and len(fake.published) == 1  # nothing changed
    page = sc.page_status()
    assert page["me"] == ME and page["last_error"] is None
    assert page["last_sent"] == {"text": sent["payload"]["text"], "to": ["Hongwei"], "working_on": 0, "committed": 0}
    [peer] = page["peers"]
    assert peer["current"] and peer["latest"]["working_on"][0]["title"] == "Make sure that Get Accounts checks the bank"
    assert "extra" not in peer["latest"]["working_on"][0]  # only the fields Senti knows
    claimed = sc.claims()
    assert sc.claim_on({"key": "other", "files": ["obp-api/src/A.scala:40"]}, "obp-api", claimed)["peer"] == "Hongwei"
    assert sc.claim_on({"key": "other", "files": ["obp-api/src/C.scala"]}, "obp-api", claimed) is None
    assert sc.claim_on({"key": "accounts-bank", "files": []}, "portal", claimed) is None


def test_when_the_obp_api_cannot_be_reached_it_is_recorded_and_nothing_else_fails(config, signal_on):
    def down(request):
        raise httpx.ConnectError("no route")
    assert "no route" in sc.check([config], client(signal_on, down))["error"]
    assert "no route" in sc.page_status()["last_error"]["text"]


def test_register_saves_the_client_in_env_without_showing_it(senti_home, monkeypatch):
    (senti_home / "senti.toml").write_text(SIGNAL)
    for key in ("ISSUER", "CLIENT_ID", "CLIENT_SECRET"):
        monkeypatch.delenv(f"SIGNAL_OIDC_{key}", raising=False)
    fake = FakeOBP()
    monkeypatch.setattr(sc, "credentials", lambda signal: tuple(
        __import__("os").environ.get(f"SIGNAL_OIDC_{k}", "") for k in ("ISSUER", "CLIENT_ID", "CLIENT_SECRET")))
    http = httpx.Client(transport=httpx.MockTransport(lambda r: fake(r) if r.url.path != "/token" else
                                                       httpx.Response(200, json={"access_token": "t", "expires_in": 300})))
    assert sc.register(sc.settings(), http) == ME
    env = (senti_home / ".env").read_text()
    assert "SIGNAL_OIDC_CLIENT_ID=new-client" in env and "SIGNAL_OIDC_CLIENT_SECRET=new-secret" in env
    assert fake.registered[0]["grant_types"] == ["client_credentials"] and fake.registered[0]["client_name"] == "Simon's Senti"
    page = sc.page_status()
    assert page["me"] == ME and page["can_register"] is False  # shown at once, and the button goes
    with pytest.raises(sc.SignalError, match="set already"):
        sc.register(sc.settings(), http)


def test_the_setup_page_registers_this_senti(config, senti_home, monkeypatch):
    from http.server import ThreadingHTTPServer
    from senti.web import make_handler
    from test_web import request as http
    (senti_home / "senti.toml").write_text(SIGNAL + '\n[[service]]\nname = "obp-api"\nkind = "obp-api"\n')
    for key in ("ISSUER", "CLIENT_ID", "CLIENT_SECRET"):
        monkeypatch.delenv(f"SIGNAL_OIDC_{key}", raising=False)
    assert sc.page_status()["can_register"] is True
    monkeypatch.setattr(sc, "register", lambda signal: ME)
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([config], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        status, data = http(port, "POST", "/api/signal/register", {}, {"Content-Type": "application/json", "Host": f"127.0.0.1:{port}"})
        assert status == 200 and json.loads(data) == {"me": ME}
    finally:
        httpd.shutdown()
        httpd.server_close()


def note_message(sequence, sender, to, text="Are you fixing the accounts check?\nI can take it otherwise."):
    return {"sequence": sequence, "sender_user_id": sender, "to_user_id": to, "message_type": "message",
            "payload": {"agent_name": "Hongwei's Senti", "from_user_id": sender, "text": text}}


def test_messages_are_sent_to_one_peer_and_kept_both_ways_as_text(config, signal_on):
    fake = FakeOBP([note_message(1, PEER, ME), note_message(2, "someone-else", ME), note_message(3, PEER, ME, text="  "),
                    status_message(4, PEER, ME)])
    c = client(signal_on, fake)
    assert sc.check([config], c)["heard"] == 2  # the peer's message and its status: not a stranger's, nor an empty one
    sent = sc.send_note(PEER, "Yes, it is staged here.\r\nI will commit it today.", c)
    assert sent["direction"] == "out" and sent["text"] == "Yes, it is staged here.\nI will commit it today."
    note = fake.published[-1]
    assert note["message_type"] == "message" and note["to_user_id"] == PEER
    assert note["payload"] == {"agent_name": "Simon's Senti", "from_user_id": ME, "text": sent["text"]}
    page = sc.peer_page(PEER)
    assert [(n["direction"], n["text"]) for n in page["notes"]] == [
        ("in", "Are you fixing the accounts check?\nI can take it otherwise."), ("out", sent["text"])]
    assert page["latest"]["agent_name"] == "Hongwei's Senti"
    assert sc.page_status()["peers"][0]["last_note"]["direction"] == "out"
    assert sc.peer_page("someone-else") is None


def test_a_message_goes_only_to_a_listed_peer_and_must_have_text(config, signal_on):
    c = client(signal_on, FakeOBP())
    with pytest.raises(sc.SignalError, match="No such peer"):
        sc.send_note("someone-else", "hello", c)
    with pytest.raises(sc.SignalError, match="Write a message"):
        sc.send_note(PEER, "   ", c)
    # A long message, such as a whole finding with its comments, goes as it is: only OBP-API limits its length
    sc.send_note(PEER, "x" * 20000, c)


def test_the_peer_page_and_sending_a_message_through_the_web(config, senti_home, signal_on, monkeypatch):
    from http.server import ThreadingHTTPServer
    from senti.web import make_handler
    from test_web import request as http
    (senti_home / "senti.toml").write_text(SIGNAL + '\n[[service]]\nname = "obp-api"\nkind = "obp-api"\n')
    fake = FakeOBP()
    real_client = sc.Client
    monkeypatch.setattr(sc, "Client", lambda signal: real_client(signal, httpx.Client(transport=httpx.MockTransport(fake))))
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([config], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    host = {"Host": f"127.0.0.1:{port}"}
    try:
        status, data = http(port, "GET", "/peer", None, host)
        assert status == 200 and b"peer-send" in data
        status, data = http(port, "POST", "/api/signal/message", {"user_id": PEER, "text": "hello"},
                            {"Content-Type": "application/json", **host})
        assert status == 200 and json.loads(data)["text"] == "hello"
        status, data = http(port, "GET", f"/api/signal/peer?user_id={PEER}", None, host)
        assert status == 200 and json.loads(data)["notes"][0]["text"] == "hello"
        status, _ = http(port, "GET", "/api/signal/peer?user_id=nobody", None, host)
        assert status == 404
        status, data = http(port, "POST", "/api/signal/message", {"user_id": "nobody", "text": "hello"},
                            {"Content-Type": "application/json", **host})
        assert status == 409
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_question_about_a_finding_carries_what_the_other_senti_knows_it_by(config, signal_on):
    about = {"service": "obp-api", "key": "accounts-bank", "files": ["obp-api/src/A.scala:12"], "number": 612, "extra": "dropped"}
    asked = note_message(5, PEER, ME, text="Have you seen this?")
    asked["payload"]["about"] = {"service": "obp-api", "key": "", "files": ["obp-api/src/B.scala:3", 7], "number": 41}
    fake = FakeOBP([asked])
    c = client(signal_on, fake)
    sc.check([config], c)
    sc.send_note(PEER, "About obp-api issue accounts-bank. Are you working on it?", c, about=about)
    assert fake.published[-1]["payload"]["about"] == {"service": "obp-api", "key": "accounts-bank", "files": ["obp-api/src/A.scala"], "number": 612}
    asked_both_ways = sc.asks()
    assert [(a["direction"], a["key"], a["files"]) for a in asked_both_ways] == [
        ("out", "accounts-bank", ["obp-api/src/A.scala"]), ("in", "", ["7", "obp-api/src/B.scala"])]
    # Matched by the same key, or by exactly the same files (a message without a key, as older Sentis sent for a security finding), and only for the same service
    by_key = sc.asks_on({"key": "accounts-bank", "files": []}, "obp-api", asked_both_ways)
    assert [(a["direction"], a["peer"]) for a in by_key] == [("out", "Hongwei")]
    by_files = sc.asks_on({"key": "other", "files": ["obp-api/src/B.scala:40", "7"]}, "obp-api", asked_both_ways)
    assert [(a["direction"], a["text"], a["number"]) for a in by_files] == [("in", "Have you seen this?", 41)]
    # Another finding in the same file is not what was asked about: neither the message sent nor the one received shows on it
    assert [a["direction"] for a in sc.asks_on({"key": "", "files": ["obp-api/src/A.scala:12"]}, "obp-api", asked_both_ways)] == ["out"]
    assert sc.asks_on({"key": "other", "files": ["obp-api/src/A.scala:900", "obp-api/src/D.scala"]}, "obp-api", asked_both_ways) == []
    assert sc.asks_on({"key": "other", "files": ["obp-api/src/B.scala:40", "obp-api/src/C.scala"]}, "obp-api", asked_both_ways) == []
    assert sc.asks_on({"key": "accounts-bank", "files": []}, "api-explorer", asked_both_ways) == []


def test_an_about_that_names_no_finding_is_left_out():
    assert sc.clean_about(None) is None
    assert sc.clean_about({"service": "obp-api"}) is None  # neither a key nor files
    assert sc.clean_about({"key": "x", "files": ["a"]}) is None  # no service
    assert sc.clean_about({"service": " obp-api ", "key": "k" * 400}) == {"service": "obp-api", "key": "k" * sc.TEXT_MAX, "files": []}
    # The asking Senti's number for the finding is kept only when it is a whole number above nought
    assert sc.clean_about({"service": "obp-api", "key": "k", "number": 612})["number"] == 612
    for not_a_number in ("612", 0, -3, True, 6.5, None):
        assert "number" not in sc.clean_about({"service": "obp-api", "key": "k", "number": not_a_number})


def test_a_signal_database_kept_before_messages_named_a_finding_gets_the_new_column(senti_home):
    import sqlite3
    old = sqlite3.connect(senti_home / sc.DB)
    old.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, peer TEXT NOT NULL, direction TEXT NOT NULL, sequence INTEGER, at INTEGER NOT NULL, text TEXT NOT NULL)")
    old.commit()
    old.close()
    kept = sc.Kept()
    try:
        assert "about" in {row[1] for row in kept.db.execute("PRAGMA table_info(notes)")}
    finally:
        kept.close()


def test_prepared_and_staging_fixes_are_in_the_status_and_its_sentence(config, signal_on):
    store = Store(config.db_path)
    for status, at in (("queued", 1), ("ready", 2), ("staging", 3)):
        made = finding(store)
        store.db.execute("UPDATE findings SET key = ?, fix_status = ?, fix_at = ? WHERE id = ?", (f"k-{status}", status, at, made))
    store.commit()
    store.close()
    status = sc.status_now([config])
    assert [w["state"] for w in status["working_on"]] == ["staging", "ready", "queued"]
    assert sc.summary(status) == "Waiting for review: t. 1 prepared, waiting for their turn to be reviewed. 1 more queued."
