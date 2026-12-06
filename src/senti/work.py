"""What Senti is working on now (a fix, a plan, a probe, a reply...), and how far it has got, kept in a database in
Senti's folder rather than in one process's memory, so that any Senti process can read it: the page can show work that
another process is doing, and work left behind by a process that stopped is not taken for work still going.

Each piece of work is a row, named by its kind (such as "fix"), a key (usually the instance's name) and an item (such as
the finding's id; 0 when there is only one per key). Its progress is a small JSON object the kind decides on, such as
{"started": ..., "steps": 3, "step": "Reading the code"}.

Every process that does work says it is alive every HEARTBEAT_SECONDS. A running row counts as running only while the
process that began it has said so within ALIVE_SECONDS: a process ID alone is not enough, because a restarted Senti can
be given the ID its last run had. A process that ends normally says so at once, and one whose process ID no longer exists
counts as stopped at once too.
"""

from __future__ import annotations

import atexit
import json
import os
import sqlite3
import threading
import time
import uuid
from threading import Thread  # its own: a test that replaces threading.Thread does not stop the heartbeat

from .home import in_home

DATABASE = "senti-work.db"
HEARTBEAT_SECONDS = 15  # how often a process says it is alive
ALIVE_SECONDS = 60  # a process that has not said so for this long has stopped

SCHEMA = """
CREATE TABLE IF NOT EXISTS processes (
    process TEXT PRIMARY KEY,   -- one run of a Senti process
    pid INTEGER NOT NULL,
    started REAL NOT NULL,
    seen REAL NOT NULL          -- when it last said it was alive; 0 once it has ended
);
CREATE TABLE IF NOT EXISTS work (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    item INTEGER NOT NULL,
    process TEXT NOT NULL,      -- the process doing it
    running INTEGER NOT NULL,   -- 0: finished, kept for what it came to (see end)
    progress TEXT NOT NULL,
    PRIMARY KEY (kind, key, item)
);
"""

PROCESS = uuid.uuid4().hex  # this run of this process
_registered: set[str] = set()  # the databases this process has said it is alive in
_lock = threading.Lock()
_heartbeat: Thread | None = None


def _connect() -> tuple[sqlite3.Connection, str]:
    path = in_home(DATABASE)
    db = sqlite3.connect(path, timeout=30, isolation_level=None)  # transactions are begun by hand
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db, path


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists, as another user's
    return True


def _alive_processes(db: sqlite3.Connection) -> set[str]:
    """The processes that said they were alive within ALIVE_SECONDS and whose process ID still exists (one killed
    without warning is gone at once, without waiting for its heartbeat to go stale)."""
    rows = db.execute("SELECT process, pid FROM processes WHERE seen >= ?", (time.time() - ALIVE_SECONDS,))
    return {process for process, pid in rows if pid == os.getpid() or _pid_alive(pid)}


def _alive(db: sqlite3.Connection, process: str) -> bool:
    return process in _alive_processes(db)


def _register(db: sqlite3.Connection, path: str) -> None:
    """Say this process is alive in this database, and keep saying so."""
    global _heartbeat
    with _lock:
        if path not in _registered:
            db.execute("INSERT OR REPLACE INTO processes (process, pid, started, seen) VALUES (?, ?, ?, ?)",
                       (PROCESS, os.getpid(), time.time(), time.time()))
            _registered.add(path)
        if _heartbeat is None:
            _heartbeat = Thread(target=_beat, name="work-heartbeat", daemon=True)
            _heartbeat.start()
            atexit.register(_ended)


def _say_alive(seen: float) -> None:
    with _lock:
        paths = list(_registered)
    for path in paths:
        try:
            db = sqlite3.connect(path, timeout=30)
            try:
                db.execute("UPDATE processes SET seen = ? WHERE process = ?", (seen, PROCESS))
                db.commit()
            finally:
                db.close()
        except sqlite3.Error:
            pass  # a test's folder that is gone, or a busy moment: said again soon


def _beat() -> None:
    while True:
        time.sleep(HEARTBEAT_SECONDS)
        _say_alive(time.time())


def _ended() -> None:
    _say_alive(0)  # stopped: its work is no longer taken for running


def begin(kind: str, key: str, item: int = 0, **progress) -> bool:
    """Record that this process has started this work, with its first progress. False, and nothing recorded, if a live
    process is doing it already."""
    db, path = _connect()
    try:
        _register(db, path)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT process, running FROM work WHERE kind = ? AND key = ? AND item = ?",
                         (kind, key, item)).fetchone()
        if row and row[1] and _alive(db, row[0]):
            db.execute("ROLLBACK")
            return False
        db.execute("INSERT OR REPLACE INTO work (kind, key, item, process, running, progress) VALUES (?, ?, ?, ?, 1, ?)",
                   (kind, key, item, PROCESS, json.dumps(progress)))
        db.execute("COMMIT")
        return True
    finally:
        db.close()


def update(kind: str, key: str, item: int = 0, add: dict[str, int] | None = None, **changes) -> None:
    """Change this work's progress: `changes` replace what they name, and `add` adds to counts (such as {"steps": 1})."""
    db, _ = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT progress FROM work WHERE kind = ? AND key = ? AND item = ? AND running = 1",
                         (kind, key, item)).fetchone()
        if row:
            progress = {**json.loads(row[0]), **changes}
            for name, more in (add or {}).items():
                progress[name] = progress.get(name, 0) + more
            db.execute("UPDATE work SET progress = ? WHERE kind = ? AND key = ? AND item = ?",
                       (json.dumps(progress), kind, key, item))
        db.execute("COMMIT")
    finally:
        db.close()


def end(kind: str, key: str, item: int = 0, **kept) -> None:
    """This work has finished. With `kept`, what it came to is kept (last() returns it); without, it is forgotten."""
    db, _ = _connect()
    try:
        if kept:
            db.execute("UPDATE work SET running = 0, progress = ? WHERE kind = ? AND key = ? AND item = ?",
                       (json.dumps(kept), kind, key, item))
        else:
            db.execute("DELETE FROM work WHERE kind = ? AND key = ? AND item = ?", (kind, key, item))
    finally:
        db.close()


def end_unless(kind: str, key: str, item: int, flag: str) -> bool:
    """End this work (forgotten) unless its progress has `flag` set, in which case the flag is cleared and the work
    goes on. In one step, so a flag set meanwhile is never lost. True if the work ended."""
    db, _ = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT progress FROM work WHERE kind = ? AND key = ? AND item = ?", (kind, key, item)).fetchone()
        progress = json.loads(row[0]) if row else {}
        if progress.get(flag):
            db.execute("UPDATE work SET progress = ? WHERE kind = ? AND key = ? AND item = ?",
                       (json.dumps({**progress, flag: False}), kind, key, item))
        else:
            db.execute("DELETE FROM work WHERE kind = ? AND key = ? AND item = ?", (kind, key, item))
        db.execute("COMMIT")
        return not progress.get(flag)
    finally:
        db.close()


def get(kind: str, key: str, item: int = 0) -> dict | None:
    """The progress of this work while a live process is doing it; None otherwise."""
    found = last(kind, key, item)
    return found["progress"] if found and found["running"] else None


def last(kind: str, key: str, item: int = 0) -> dict | None:
    """{"running": ..., "progress": ...} for this work: running only while a live process is doing it. Work that was
    running in a process that stopped comes back as not running, with the progress it had. None if there is none."""
    db, _ = _connect()
    try:
        row = db.execute("SELECT process, running, progress FROM work WHERE kind = ? AND key = ? AND item = ?",
                         (kind, key, item)).fetchone()
        if not row:
            return None
        return {"running": bool(row[1]) and _alive(db, row[0]), "progress": json.loads(row[2])}
    finally:
        db.close()


def running(kind: str, key: str | None = None) -> dict[tuple[str, int], dict]:
    """Every piece of this kind of work a live process is doing (for one key, if given): (key, item) → progress."""
    db, _ = _connect()
    try:
        alive = _alive_processes(db)
        rows = db.execute("SELECT key, item, process, progress FROM work WHERE kind = ? AND running = 1"
                          + (" AND key = ?" if key is not None else ""), (kind, key) if key is not None else (kind,))
        return {(r[0], r[1]): json.loads(r[3]) for r in rows if r[2] in alive}
    finally:
        db.close()
