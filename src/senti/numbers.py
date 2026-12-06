"""One set of numbers for findings and feature requests, across every instance: #523 is one thing wherever it is shown.

Each instance keeps its own database, so the numbers come from a counter shared by all of them, in Senti's home
(sentinel-numbers.db). A new finding or feature request takes the next number as its id, so the links, buttons and
Go to finding work as before. What was numbered before the counter keeps its number; the counter starts above every
number in use, and at SENTINEL_FIRST_NUMBER (500) at least.
"""

import glob
import os
import sqlite3

from .home import in_home

NUMBERS_DB = "sentinel-numbers.db"
FIRST = 500  # where the numbers start, unless SENTINEL_FIRST_NUMBER says otherwise
NUMBERED = ("findings", "wanted", "noticed")  # the tables whose ids are numbers from here


def _highest_in_use() -> int:
    """The highest id in use in any instance's database in Senti's home, before the counter."""
    highest = 0
    for path in glob.glob(in_home("sentinel*.db")):
        if os.path.basename(path) in (NUMBERS_DB, "sentinel-source.db"):
            continue
        try:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                for table in NUMBERED:
                    if table in tables:
                        highest = max(highest, db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0])
            finally:
                db.close()
        except sqlite3.Error:
            continue  # not one of Senti's databases, or busy: the numbers of the others are enough
    return highest


def take(at_least: int = 0) -> int:
    """The next number, never given out before, and above `at_least` (the highest id in the asking database)."""
    db = sqlite3.connect(in_home(NUMBERS_DB), timeout=30, isolation_level=None)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS counter (id INTEGER PRIMARY KEY CHECK (id = 1), next INTEGER NOT NULL)")
        db.execute("BEGIN IMMEDIATE")  # one process at a time: two never take the same number
        row = db.execute("SELECT next FROM counter WHERE id = 1").fetchone()
        if row is None:
            first = int(os.environ.get("SENTINEL_FIRST_NUMBER") or FIRST)
            number = max(first, _highest_in_use() + 1)
        else:
            number = row[0]
        number = max(number, at_least + 1)
        db.execute("INSERT INTO counter (id, next) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET next = excluded.next",
                   (number + 1,))
        db.execute("COMMIT")
        return number
    finally:
        db.close()
