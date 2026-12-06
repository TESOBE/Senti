"""Delete an observation, a feature request or a goal, or move it to another of the three: the person's text (and an
attached file, which a goal cannot keep) goes into a new one of the other kind, and the old one is deleted.

What was made of the old one goes with it: an observation's answer from the analyst, a feature request's plan and
questions (its notes are kept, added to the text), a goal's measure. Commits made for a feature request stay in git,
and a goal's steps stay as feature requests of their own. The Resilience page's Address this follows: an issue
addressed by what was moved links to the new one, and one addressed by what was deleted can be addressed again.

A moved observation or feature request is looked into or planned as a new one would be (the caller starts the
observation's analysis, as it holds the analyst).
"""

import json
import logging

from . import goals, wanted
from .config import Config
from .resilience import ADDRESSED
from .store import Store

logger = logging.getLogger(__name__)

KINDS = ("noticed", "wanted", "goal")
NAMES = {"noticed": "observation", "wanted": "feature request", "goal": "goal"}


def _read(store: Store, kind: str, item_id: int) -> dict:
    """The text and attached file of the item, or ValueError when there is none."""
    table = {"noticed": "noticed", "wanted": "wanted", "goal": "goals"}[kind]
    row = store.db.execute(f"SELECT * FROM {table} WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise ValueError(f"No {NAMES[kind]} {item_id}")
    row = dict(row)
    text = row["text"]
    if kind == "wanted" and (notes := json.loads(row["notes"] or "[]")):
        text += "\n\n" + "\n".join(f"Added later: {note}" for note in notes)
    return {"text": text, "attachment_name": row.get("attachment_name"), "attachment": row.get("attachment")}


def _repoint(store: Store, kind: str, item_id: int, to: dict | None) -> None:
    """Resilience issues addressed by the item: link them to `to` ({"kind", "id"}), or forget them (None)."""
    for row in store.db.execute("SELECT key, value FROM state WHERE key LIKE ?", (ADDRESSED + "%",)).fetchall():
        if json.loads(row["value"]) == {"kind": kind, "id": item_id}:
            if to is None:
                store.db.execute("DELETE FROM state WHERE key = ?", (row["key"],))
            else:
                store.set_state(row["key"], to)


def _delete(config: Config, kind: str, item_id: int) -> None:
    if kind == "wanted":
        wanted.remove(config, item_id)  # refused while it is planned or a part is queued, being built or staged
    store = Store(config.db_path)
    try:
        if kind == "noticed":
            store.db.execute("DELETE FROM noticed WHERE id = ?", (item_id,))
            store.drop_item_finding("observation", item_id)
        elif kind == "goal":
            store.db.execute("DELETE FROM goals WHERE id = ?", (item_id,))
            store.db.execute("UPDATE wanted SET goal_id = NULL WHERE goal_id = ?", (item_id,))
            store.clear_in_focus()  # judged again against the goals left
        else:
            store.db.execute("UPDATE probes SET wanted_id = NULL WHERE wanted_id = ?", (item_id,))
        store.commit()
    finally:
        store.close()


def delete(config: Config, kind: str, item_id: int) -> dict:
    if kind not in KINDS:
        raise ValueError("kind must be noticed, wanted or goal")
    store = Store(config.db_path)
    try:
        _read(store, kind, item_id)
    finally:
        store.close()
    _delete(config, kind, item_id)
    store = Store(config.db_path)
    try:
        _repoint(store, kind, item_id, None)
        store.commit()
    finally:
        store.close()
    return {"deleted": item_id}


def move(config: Config, kind: str, item_id: int, to: str) -> dict:
    """Make the item a `to` instead. Returns {"kind", "id"} of the new one, and "dropped": the name of an attached file
    that a goal could not keep."""
    if kind not in KINDS or to not in KINDS:
        raise ValueError("kind must be noticed, wanted or goal")
    if kind == to:
        raise ValueError(f"It is a {NAMES[kind]} already")
    store = Store(config.db_path)
    try:
        item = _read(store, kind, item_id)
    finally:
        store.close()
    _delete(config, kind, item_id)  # first: a feature request being built refuses, and nothing is made
    store = Store(config.db_path)
    try:
        if to == "noticed":
            new_id = store.add_noticed(item["text"], item["attachment_name"], item["attachment"])
        elif to == "wanted":
            new_id = wanted.add(config, item["text"], item["attachment_name"], item["attachment"])
        else:
            new_id = goals.add(config, item["text"])
        _repoint(store, kind, item_id, {"kind": to, "id": new_id})
        store.commit()
    finally:
        store.close()
    if to == "wanted":
        try:
            wanted.start_planning(config, new_id)
        except ValueError as e:
            logger.warning("Could not plan feature request %s: %s", new_id, e)
    moved = {"kind": to, "id": new_id}
    if to == "goal" and item["attachment"]:
        moved["dropped"] = item["attachment_name"] or "the attached file"
    return moved
