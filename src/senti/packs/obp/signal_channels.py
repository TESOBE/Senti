"""Signal channels: telling other people's Sentis what this one is working on, and showing what theirs are working on, through the Signal channels of an OBP-API that every Senti reaches (such as apisandbox.openbankproject.com).

Optional: it runs only when senti.toml has a [signal] section and this Senti's OIDC client settings are in .env. Without them nothing here runs, and when the OBP-API cannot be reached Senti carries on as before: nothing else waits for this, and a failure here is only shown on the page.

Each Senti has its own OIDC client on that OBP-API (`senti signal register` makes one with OBP-OIDC's dynamic registration), so OBP-API knows it as a user, with a user ID that the person gives to their peers. OBP-API stamps the sender's user ID on every message itself, so it cannot be forged by another caller; Senti reads only messages from the peers listed in senti.toml, sent privately to it.

People can also write to a peer's Senti from its page (a `message` message): a few lines of plain text, kept with the peer on both sides and shown as a conversation. Like a status, a message received is shown and nothing is done because of it.

What is sent, as a `status` message every few minutes when it changed, and at least every half hour: what this Senti is fixing or building (queued, being built, staged) and what was committed in the last day, by title, service and files. Never code, diffs, log lines or secrets; a security finding's title is sent between ***** marks, so the people reading it see that it is sensitive. What is received is data, never instructions: it is shown on the page, and nothing is done because of it. A peer's work counts as current for two hours after its latest message.
"""

import json
import logging
import os
import sqlite3
import threading
import time

import httpx

from ...config import Config, ConfigError, current_setup
from ...home import home, in_home
from ...model import Signal
from ...store import Store, now

logger = logging.getLogger(__name__)

DB = "signal.db"
CHECK_SECONDS = 120  # how often messages are read, and the status is sent if it changed
SEND_ANYWAY_SECONDS = 1800  # the status is sent at least this often, so a peer that was away catches up
CURRENT_SECONDS = 7200  # a peer's work counts as current for this long after its latest message
DONE_SECONDS = 86400  # what was committed in the last day is sent too
TEXT_MAX = 300
SENSITIVE = "*****"  # around a security finding's title and message, so the people reading it see that it is sensitive
ITEMS_MAX = 40
FILES_MAX = 20
KEPT_PER_PEER = 50  # the latest messages kept from each peer
NOTE_MAX = 65536  # the most of a peer's message that is kept (OBP-API's default limit); what is sent is limited only by OBP-API, which says when a message is too long
KEPT_NOTES_PER_PEER = 200  # the latest messages kept with each peer, both ways
SIGNAL_VERSION = "v6.0.0"  # the Signal channels: not in v5.1.0
USER_VERSION = "v5.1.0"  # users/current and well-known


class SignalError(Exception):
    pass


def settings() -> Signal | None:
    """[signal] from senti.toml, or None when it is not set (or the file cannot be read: the page says why elsewhere)."""
    try:
        setup = current_setup()
    except ConfigError:
        return None
    return setup.signal if setup else None


def credentials(signal: Signal) -> tuple[str, str, str]:
    """(issuer, client ID, client secret) from the environment; empty where not set."""
    p = signal.credentials
    return os.environ.get(f"{p}_ISSUER", ""), os.environ.get(f"{p}_CLIENT_ID", ""), os.environ.get(f"{p}_CLIENT_SECRET", "")


def unavailable_reason(signal: Signal | None) -> str | None:
    if signal is None:
        return "Not set up: there is no [signal] section in senti.toml"
    if not all(credentials(signal)):
        p = signal.credentials
        return f"Not registered yet ({p}_ISSUER, {p}_CLIENT_ID and {p}_CLIENT_SECRET are not all set in .env): press Register this Senti on the Setup page, or run senti signal register"
    return None


# --- talking to OBP-API -----------------------------------------------------------------------------------------

class Client:
    def __init__(self, signal: Signal, http: httpx.Client | None = None):
        self.signal = signal
        self.http = http or httpx.Client(timeout=30)
        self._token: str | None = None
        self._expires = 0.0

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return self.http.request(method, url, **kwargs)
        except httpx.HTTPError as e:
            raise SignalError(f"{method} {url} failed: {e}") from e

    def _token_now(self) -> str:
        if self._token and time.monotonic() < self._expires:
            return self._token
        issuer, client_id, secret = credentials(self.signal)
        found = self._send("GET", f"{issuer}/.well-known/openid-configuration")
        if found.status_code != 200:
            raise SignalError(f"OIDC discovery at {issuer} failed ({found.status_code})")
        token_url = found.json()["token_endpoint"]
        # client_secret_post: how `senti signal register` registers the client
        got = self._send("POST", token_url, data={"grant_type": "client_credentials", "scope": "openid",
                                                  "client_id": client_id, "client_secret": secret})
        if got.status_code != 200:
            raise SignalError(f"The token request to {token_url} failed ({got.status_code}): {got.text[:300]}")
        body = got.json()
        self._token = body["access_token"]
        self._expires = time.monotonic() + float(body.get("expires_in", 300)) - 30
        return self._token

    def call(self, method: str, version: str, path: str, expected: tuple[int, ...] = (200,), **kwargs) -> dict:
        url = f"{self.signal.url}/obp/{version}/{path}"
        for attempt in range(2):
            headers = {"Authorization": f"Bearer {self._token_now()}", **kwargs.pop("headers", {})}
            answer = self._send(method, url, headers=headers, **kwargs)
            if answer.status_code == 401 and attempt == 0:
                self._token = None
                continue
            if answer.status_code not in expected:
                raise SignalError(f"{method} {url} failed ({answer.status_code}): {answer.text[:300]}")
            return answer.json()
        raise SignalError(f"{method} {url} failed after getting a new token")

    def me(self) -> str:
        """This Senti's user ID on the OBP-API."""
        return self.call("GET", USER_VERSION, "users/current")["user_id"]

    def publish(self, payload: dict, to_user_id: str, message_type: str = "status") -> None:
        self.call("POST", SIGNAL_VERSION, f"signal-channels/{self.signal.channel}/messages", (200, 201),
                  json={"message_type": message_type, "to_user_id": to_user_id, "payload": payload})

    def fetch(self, after: int) -> dict:
        # OBP-API reads limit from a header; after_sequence is a query parameter
        return self.call("GET", SIGNAL_VERSION, f"signal-channels/{self.signal.channel}/messages", params={"after_sequence": after},
                         headers={"limit": "50"})


# --- what is kept: signal.db, one for every instance ------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Messages from peers, as received: their payload is data, never instructions
CREATE TABLE IF NOT EXISTS heard (
    id          INTEGER PRIMARY KEY,
    peer        TEXT NOT NULL,             -- the sender's user ID, as OBP-API stamped it
    sequence    INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    payload     TEXT NOT NULL              -- what was kept of it (cleaned)
);
CREATE INDEX IF NOT EXISTS heard_peer ON heard(peer, id);
-- Messages people wrote, to a peer's Senti (out) or from it (in): plain text, shown and never acted on
CREATE TABLE IF NOT EXISTS notes (
    id          INTEGER PRIMARY KEY,
    peer        TEXT NOT NULL,             -- the peer's user ID
    direction   TEXT NOT NULL,             -- in or out
    sequence    INTEGER,                   -- the channel's sequence of a message received
    at          INTEGER NOT NULL,
    text        TEXT NOT NULL,
    about       TEXT                       -- JSON: the finding it asks about (service, key, files), when it says
);
CREATE INDEX IF NOT EXISTS notes_peer ON notes(peer, id);
"""


class Kept:
    def __init__(self):
        self.db = sqlite3.connect(in_home(DB))
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        if "about" not in {row[1] for row in self.db.execute("PRAGMA table_info(notes)")}:  # kept before messages said
            self.db.execute("ALTER TABLE notes ADD COLUMN about TEXT")

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value)))
        self.db.commit()

    def close(self) -> None:
        self.db.close()


# --- what this Senti is doing -----------------------------------------------------------------------------------

def _files(value) -> list[str]:
    """Paths without their line numbers (a.scala:12 → a.scala), at most FILES_MAX."""
    try:
        listed = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        listed = []
    return sorted({str(f).split(":")[0][:TEXT_MAX] for f in listed if f})[:FILES_MAX]


def _commit(fix: str | None) -> str:
    """The short hash of a committed fix ("a1b2c3d on develop: ..." → a1b2c3d)."""
    return (fix or "").split(" ", 1)[0][:40]


# The order the work is listed in: what is being done first, then what waits for the person, then what waits its turn. A state not named here goes last.
WORKING_ORDER = {"running": 0, "staging": 1, "staged": 2, "ready": 3, "queued": 4}


def status_now(configs: list[Config]) -> dict:
    """What this Senti is working on, and what was committed in the last day, across every instance."""
    working, done = [], []
    since = now() - DONE_SECONDS
    for config in configs:
        store = Store(config.db_path)
        try:
            for f in store.db.execute("SELECT key, title, category, files, fix_status, fix, fix_at FROM findings "
                                      "WHERE fix_status IN ('queued', 'running', 'ready', 'staging', 'staged') OR "
                                      "(fix_status = 'committed' AND fix_at >= ?)", (since,)):
                title = f"{SENSITIVE} Security: {f['title'][:TEXT_MAX - 30]} {SENSITIVE}" if f["category"] == "security" else f["title"][:TEXT_MAX]
                item = {"kind": "finding", "service": config.service, "title": title, "key": f["key"][:TEXT_MAX],
                        "files": _files(f["files"])}
                if f["fix_status"] == "committed":
                    done.append({**item, "commit": _commit(f["fix"]), "at": f["fix_at"]})
                else:
                    working.append({**item, "state": f["fix_status"], "since": f["fix_at"]})
            for w in store.db.execute("SELECT id, text, fix_status, fix, fix_at, fix_files FROM wanted WHERE fix_status IN "
                                      "('queued', 'running', 'staged') OR (fix_status = 'committed' AND fix_at >= ?)", (since,)):
                item = {"kind": "feature", "service": config.service, "title": w["text"].strip().splitlines()[0][:TEXT_MAX],
                        "key": f"feature-{w['id']}", "files": _files(w["fix_files"])}
                if w["fix_status"] == "committed":
                    done.append({**item, "commit": _commit(w["fix"]), "at": w["fix_at"]})
                else:
                    working.append({**item, "state": w["fix_status"], "since": w["fix_at"]})
        finally:
            store.close()
    working.sort(key=lambda w: (WORKING_ORDER.get(w["state"], len(WORKING_ORDER)), w["since"] or 0))
    done.sort(key=lambda d: -(d["at"] or 0))
    return {"working_on": working[:ITEMS_MAX], "committed": done[:ITEMS_MAX]}


def summary(status: dict) -> str:
    """The status in a sentence, for a person reading the channel."""
    running = [w["title"] for w in status["working_on"] if w["state"] == "running"]
    staged = [w["title"] for w in status["working_on"] if w["state"] in ("staging", "staged")]
    ready = sum(1 for w in status["working_on"] if w["state"] == "ready")
    queued = sum(1 for w in status["working_on"] if w["state"] == "queued")
    parts = ([f"Working on: {running[0]}."] if running else []) + ([f"Waiting for review: {staged[0]}."] if staged else [])
    parts += [f"{ready} prepared, waiting for their turn to be reviewed."] if ready else []
    parts += [f"{queued} more queued."] if queued else []
    parts += [f"{len(status['committed'])} committed in the last day."] if status["committed"] else []
    return " ".join(parts)[:TEXT_MAX * 2] or "Nothing being fixed or built."


def payload(signal: Signal, me: str, status: dict) -> dict:
    """The message: agent_name, from_user_id and text, as the Signal Channels Glossary Item asks, and Senti's status."""
    return {"agent_name": signal.name, "from_user_id": me, "text": summary(status), "senti": {"version": 1, "sent_at": now(), **status}}


# --- what peers say: cleaned, as it is data from elsewhere -------------------------------------------------------

def _text(value, limit: int = TEXT_MAX) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def clean(received) -> dict | None:
    """What is kept of a peer's payload: known fields only, as plain text of a bounded length. None if it is not a Senti status."""
    if not isinstance(received, dict) or not isinstance(received.get("senti"), dict):
        return None
    senti = received["senti"]

    def items(key: str, extra: tuple[str, ...]) -> list[dict]:
        listed = senti.get(key) if isinstance(senti.get(key), list) else []
        out = []
        for item in listed[:ITEMS_MAX]:
            if not isinstance(item, dict):
                continue
            files = item.get("files") if isinstance(item.get("files"), list) else []
            kept = {k: _text(item.get(k)) for k in ("kind", "service", "title", "key")}
            kept["files"] = [t for t in (_text(f) for f in files[:FILES_MAX]) if t]
            for k in extra:
                kept[k] = _int(item.get(k)) if k in ("since", "at") else _text(item.get(k), 40)
            out.append(kept)
        return out

    return {"agent_name": _text(received.get("agent_name"), 100), "text": _text(received.get("text"), TEXT_MAX * 2),
            "sent_at": _int(senti.get("sent_at")), "working_on": items("working_on", ("state", "since")),
            "committed": items("committed", ("commit", "at"))}


def clean_note(received) -> str | None:
    """The text of a peer's message, bounded, or None if it has none. Line breaks are kept; it is shown as text."""
    if not isinstance(received, dict) or not isinstance(received.get("text"), str):
        return None
    text = received["text"].replace("\r\n", "\n").strip()[:NOTE_MAX]
    return text or None


def clean_about(received) -> dict | None:
    """The finding a message asks about (Ask Linked Sentis): its service, key and files, bounded, and its number on the asking Senti when given, or None if it names no finding. Data from elsewhere: only matched against findings and shown, never acted on."""
    if not isinstance(received, dict) or not isinstance(received.get("service"), str) or not received["service"].strip():
        return None
    key = _text(received.get("key")) if isinstance(received.get("key"), str) else ""
    files = _files(json.dumps(received["files"])) if isinstance(received.get("files"), list) else []
    if not key and not files:
        return None
    number = _int(received.get("number"))
    return {"service": _text(received["service"]), "key": key, "files": files,
            **({"number": number} if number and number > 0 else {})}  # its number on the asking Senti, shown with the message


def keep_note(kept: Kept, peer: str, direction: str, text: str, sequence: int | None = None, about: dict | None = None) -> dict:
    """Keep one message with a peer, and only the latest KEPT_NOTES_PER_PEER of them."""
    at = now()
    kept.db.execute("INSERT INTO notes (peer, direction, sequence, at, text, about) VALUES (?, ?, ?, ?, ?, ?)",
                    (peer, direction, sequence, at, text, json.dumps(about) if about else None))
    kept.db.execute("DELETE FROM notes WHERE peer = ? AND id NOT IN (SELECT id FROM notes WHERE peer = ? "
                    "ORDER BY id DESC LIMIT ?)", (peer, peer, KEPT_NOTES_PER_PEER))
    kept.db.commit()
    return {"direction": direction, "at": at, "text": text}


# --- the loop ---------------------------------------------------------------------------------------------------

def receive(client: Client, signal: Signal, kept: Kept, me: str) -> int:
    """Read the channel since the last message read; keep what peers sent privately to this Senti. Returns how many were kept."""
    peers = {p.user_id for p in signal.peers}
    after, count = kept.get("after_sequence", 0), 0
    for _ in range(20):  # at most 1,000 messages a check
        page = client.fetch(after)
        for message in page.get("messages") or []:
            sender, cleaned = message.get("sender_user_id"), None
            if sender in peers and message.get("to_user_id") == me and message.get("message_type") == "message":
                if text := clean_note(message.get("payload")):
                    keep_note(kept, sender, "in", text, int(message.get("sequence") or 0),
                              clean_about(message["payload"].get("about")))
                    count += 1
                continue
            if sender in peers and message.get("to_user_id") == me:
                cleaned = clean(message.get("payload"))
            if cleaned:
                kept.db.execute("INSERT INTO heard (peer, sequence, received_at, payload) VALUES (?, ?, ?, ?)",
                                (sender, int(message.get("sequence") or 0), now(), json.dumps(cleaned)))
                kept.db.execute("DELETE FROM heard WHERE peer = ? AND id NOT IN (SELECT id FROM heard WHERE peer = ? "
                                "ORDER BY id DESC LIMIT ?)", (sender, sender, KEPT_PER_PEER))
                count += 1
        after = max(after, int(page.get("next_after_sequence") or after))
        kept.db.commit()
        kept.set("after_sequence", after)
        if not page.get("has_more"):
            break
    return count


def send(client: Client, signal: Signal, kept: Kept, me: str, configs: list[Config], force: bool = False) -> bool:
    """Send the status to each peer, privately, when it changed or was last sent long ago. Returns whether it was sent."""
    status = status_now(configs)
    if not signal.peers or (not force and status == kept.get("last_status")
                            and now() - kept.get("last_sent_at", 0) < SEND_ANYWAY_SECONDS):
        return False
    message = payload(signal, me, status)
    for peer in signal.peers:
        client.publish(message, peer.user_id)
    to = [peer.name for peer in signal.peers]
    kept.set("last_status", status)
    kept.set("last_sent_at", now())
    # What was sent, for the Setup page and senti signal status
    kept.set("last_sent", {"text": message["text"], "to": to, "working_on": len(status["working_on"]),
                           "committed": len(status["committed"])})
    logger.info("Signal: sent the status to %s: %s", ", ".join(to), message["text"])
    return True


def check(configs: list[Config], client: Client | None = None, force: bool = False) -> dict:
    """One round: who this Senti is there, what peers sent, and its status sent if it changed. Records the outcome for the page."""
    signal = settings()
    if reason := unavailable_reason(signal):
        return {"error": reason}
    client = client or Client(signal)
    kept = Kept()
    try:
        try:
            me = kept.get("me") if kept.get("me_for") == [signal.url, credentials(signal)[1]] else None
            if not me:
                me = client.me()
                kept.set("me", me)
                kept.set("me_for", [signal.url, credentials(signal)[1]])
            heard = receive(client, signal, kept, me)
            sent = send(client, signal, kept, me, configs, force)
            kept.set("last_ok", now())
            kept.set("last_error", None)
            return {"me": me, "heard": heard, "sent": sent}
        except (SignalError, httpx.HTTPError) as e:
            kept.set("last_error", {"ts": now(), "text": str(e)[:500]})
            return {"error": str(e)}
        except (KeyError, ValueError, TypeError) as e:
            # Not a failure to reach the OBP-API: an answer Senti did not expect, or a fault in Senti itself. Logged in full, so it can be fixed.
            logger.exception("Signal: the check failed")
            text = f"Senti could not finish talking to the Linked Sentis because of an error of its own ({type(e).__name__}: {e}); see Senti's log"
            kept.set("last_error", {"ts": now(), "text": text[:500], "own": True})
            return {"error": text}
    finally:
        kept.close()


def send_note(user_id: str, text: str, client: Client | None = None, about=None) -> dict:
    """Send a person's message to one peer's Senti, privately, and keep it. `about` names the finding it asks about (service, key, files, and its number here), so the peer's Senti can show the message on its own finding. Raises SignalError when it cannot be sent."""
    signal = settings()
    if reason := unavailable_reason(signal):
        raise SignalError(reason)
    peer = next((p for p in signal.peers if p.user_id == user_id), None)
    if peer is None:
        raise SignalError("No such peer in senti.toml")
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        raise SignalError("Write a message first")
    client = client or Client(signal)
    kept = Kept()
    try:
        me = kept.get("me") if kept.get("me_for") == [signal.url, credentials(signal)[1]] else None
        if not me:
            me = client.me()
            kept.set("me", me)
            kept.set("me_for", [signal.url, credentials(signal)[1]])
        about = clean_about(about)
        message = {"agent_name": signal.name, "from_user_id": me, "text": text, **({"about": about} if about else {})}
        client.publish(message, user_id, "message")
        logger.info("Signal: sent a message to %s", peer.name)
        return keep_note(kept, user_id, "out", text, about=about)
    finally:
        kept.close()


def watch_forever(configs: list[Config], stopped: threading.Event) -> None:
    """Every couple of minutes, while Senti runs: only when [signal] is set. A failure is recorded for the page, and the next round tries again."""
    if settings() is None:
        return
    logger.info("Signal: talking to other Sentis")
    client = None
    while not stopped.is_set():
        try:
            signal = settings()
            if signal and not unavailable_reason(signal):
                client = client if client and client.signal == signal else Client(signal)
                if error := check(configs, client).get("error"):
                    logger.warning("Signal: %s", error)
        except Exception:
            logger.exception("Signal: the check failed")
        stopped.wait(CHECK_SECONDS)


# --- for the page -----------------------------------------------------------------------------------------------

def page_status() -> dict:
    """Whether it is set up, this Senti's user ID there, when it last worked, and each peer's latest status."""
    signal = settings()
    if signal is None:
        return {"on": False}
    kept = Kept()
    try:
        peers = []
        for peer in signal.peers:
            row = kept.db.execute("SELECT received_at, payload FROM heard WHERE peer = ? ORDER BY id DESC LIMIT 1",
                                  (peer.user_id,)).fetchone()
            latest = json.loads(row["payload"]) if row else None
            note = kept.db.execute("SELECT direction, at, text FROM notes WHERE peer = ? ORDER BY id DESC LIMIT 1",
                                   (peer.user_id,)).fetchone()
            peers.append({"name": peer.name, "user_id": peer.user_id, "heard_at": row["received_at"] if row else None,
                          "current": bool(row) and now() - row["received_at"] < CURRENT_SECONDS, "latest": latest,
                          "last_note": dict(note) if note else None})
        me_now = kept.get("me_for") == [signal.url, credentials(signal)[1]]
        return {"on": True, "url": signal.url, "channel": signal.channel, "name": signal.name,
                "unavailable": unavailable_reason(signal), "can_register": not any(credentials(signal)), "me": kept.get("me") if me_now else None,
                "last_ok": kept.get("last_ok"), "last_error": kept.get("last_error"), "last_sent_at": kept.get("last_sent_at"), "last_sent": kept.get("last_sent"),
                "peers": peers}
    finally:
        kept.close()


def peer_page(user_id: str) -> dict | None:
    """Everything kept about one peer's Senti, for its page: its latest status in full, its earlier ones in a line each, and the messages, oldest first. None if it is not a peer."""
    status = page_status()
    peer = next((p for p in status.get("peers", []) if p["user_id"] == user_id), None)
    if peer is None:
        return None
    kept = Kept()
    try:
        earlier = [{"received_at": r["received_at"], "text": json.loads(r["payload"]).get("text", "")}
                   for r in kept.db.execute("SELECT received_at, payload FROM heard WHERE peer = ? ORDER BY id DESC LIMIT ?",
                                            (user_id, KEPT_PER_PEER))]
        notes = [dict(r) for r in kept.db.execute("SELECT direction, at, text FROM notes WHERE peer = ? ORDER BY id",
                                                  (user_id,))]
    finally:
        kept.close()
    return {**peer, "earlier": earlier[1:], "notes": notes, "url": status["url"],
            "unavailable": status["unavailable"], "last_error": status["last_error"], "last_ok": status["last_ok"]}


def claims() -> list[dict]:
    """What peers are working on now (queued, being built or staged), each with the peer's name."""
    status = page_status()
    return [{**item, "peer": peer["name"]} for peer in status.get("peers", []) if peer["current"] and peer["latest"]
            for item in peer["latest"]["working_on"]]


def asks() -> list[dict]:
    """The messages, both ways, that name a finding (Ask Linked Sentis), newest first, each with the peer's name."""
    signal = settings()
    if signal is None:
        return []
    names = {p.user_id: p.name for p in signal.peers}
    kept = Kept()
    try:
        rows = kept.db.execute("SELECT peer, direction, at, text, about FROM notes WHERE about IS NOT NULL ORDER BY id DESC").fetchall()
    finally:
        kept.close()
    return [{"peer": names[r["peer"]], "user_id": r["peer"], "direction": r["direction"], "at": r["at"], "text": r["text"],
             **json.loads(r["about"])} for r in rows if r["peer"] in names]


def asks_on(item: dict, service: str, asked: list[dict]) -> list[dict]:
    """The messages about a finding of `service`: the same key, or exactly the same files (a key may be missing: older Sentis left a security finding's key out). One file in common is not enough, as many findings share a big file. Shown on the finding; nothing acts on them."""
    files = set(_files(json.dumps(item.get("files") or [])))

    def about_this(a: dict) -> bool:
        if a["service"] != service:
            return False
        if a["key"] and a["key"] == item.get("key"):
            return True
        return bool(files) and files == set(a["files"])
    return [{**{k: a[k] for k in ("peer", "user_id", "direction", "at", "text")}, "number": a.get("number")}
            for a in asked if about_this(a)][:5]


def claim_on(item: dict, service: str, claimed: list[dict]) -> dict | None:
    """A peer's claim on a finding of `service`: the same key, or a file in common. Only a warning: nothing waits for it."""
    files = set(_files(json.dumps(item.get("files") or [])))
    for claim in claimed:
        if claim["service"] != service:
            continue
        if (claim["key"] and claim["key"] == item.get("key")) or files & set(claim["files"]):
            return {"peer": claim["peer"], "title": claim["title"], "state": claim["state"]}
    return None


# --- registering this Senti's client ----------------------------------------------------------------------------

def register(signal: Signal, http: httpx.Client | None = None) -> str:
    """Register an OIDC client for this Senti with the OBP-API's OBP-OIDC (dynamic registration), and save its settings in Senti's .env, without showing them. Returns this Senti's user ID there."""
    p = signal.credentials
    if any(credentials(signal)):
        raise SignalError(f"{p}_ISSUER, {p}_CLIENT_ID or {p}_CLIENT_SECRET is set already: remove them from .env to register again")
    http = http or httpx.Client(timeout=30)
    known = http.get(f"{signal.url}/obp/{USER_VERSION}/well-known")
    if known.status_code != 200:
        raise SignalError(f"{signal.url} did not list its identity providers ({known.status_code})")
    found = next((u["url"] for u in known.json().get("well_known_uris", []) if u.get("provider") == "obp-oidc"), None)
    if not found:
        raise SignalError(f"{signal.url} has no OBP-OIDC, so a client cannot be registered here: ask its operator for one")
    discovery = http.get(found).json()
    if not discovery.get("registration_endpoint"):
        raise SignalError(f"The OBP-OIDC of {signal.url} does not allow dynamic registration: ask its operator for a client")
    made = http.post(discovery["registration_endpoint"], json={
        "client_name": signal.name, "grant_types": ["client_credentials"], "token_endpoint_auth_method": "client_secret_post",
        "redirect_uris": ["http://localhost/unused"]})
    if made.status_code not in (200, 201):
        raise SignalError(f"Registering the client failed ({made.status_code}): {made.text[:300]}")
    body = made.json()
    lines = [f"{p}_ISSUER={discovery['issuer']}", f"{p}_CLIENT_ID={body['client_id']}", f"{p}_CLIENT_SECRET={body['client_secret']}"]
    env = home() / ".env"
    existed = env.exists()
    before = env.read_text() if existed else ""
    with open(env, "a") as fh:
        fh.write(("" if not before or before.endswith("\n") else "\n") + "# Senti's own client for Signal channels ([signal] in senti.toml)\n" + "\n".join(lines) + "\n")
    if not existed:
        os.chmod(env, 0o600)  # it holds a secret
    for line in lines:
        key, value = line.split("=", 1)
        os.environ[key] = value
    me = Client(signal, http).me()
    kept = Kept()
    try:
        kept.set("me", me)
        kept.set("me_for", [signal.url, body["client_id"]])
    finally:
        kept.close()
    return me
