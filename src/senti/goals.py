"""Goals: a medium to long term aim for a service, such as "test coverage of 80 % or more" or "no more Scala ABAC
rules", that one feature request would not reach. They are kept on the Goals page (/goals), per instance as feature
requests are.

Senti works towards the open goals in three ways:
- Every AI run on the service is told them (context.py), and marks a finding that stands in the way of one, or would
  move towards one, `in_focus`, which raises its priority as the Focus does.
- At most once a day per instance (STEP_SECONDS), Senti suggests the next step towards one: a feature request, linked
  to the goal, that Claude plans and builds only when the person presses Start. A goal whose step is not done yet gets
  no other, and the goal that waited longest goes first. The person can also ask for a step on the page.
- A goal made from a Resilience issue (Address this) has a measure: the Resilience item it came from. Senti shows the
  item's latest value as its progress, and marks the goal met when the item no longer notes an issue.

The person can close a goal, and open it again.
"""

import json
import logging

from . import wanted
from .analyst import unavailable_reason
from .config import Config
from .store import Store, now

logger = logging.getLogger(__name__)

TEXT_MAX = 20_000
STEP_SECONDS = 86400  # at most one step suggested by Senti by itself a day, on each instance
STEP_AT = "goal-step-at"  # state key: when Senti last suggested a step by itself
STATUSES = ("open", "met", "closed")


def add(config: Config, text: str, measure: dict | None = None) -> int:
    """Record a goal, with the Resilience item that measures it ({"part", "item"}) if it came from one."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Say what the goal is")
    if len(text) > TEXT_MAX:
        raise ValueError(f"Say it in at most {TEXT_MAX:,} characters")
    store = Store(config.db_path)
    try:
        goal_id = store.db.execute("INSERT INTO goals (ts, text, measure) VALUES (?, ?, ?)",
                                   (now(), text.strip(), json.dumps(measure) if measure else None)).lastrowid
        store.clear_in_focus()  # judged again against the new goals at the next analysis
        store.commit()
        return goal_id
    finally:
        store.close()


def _goal(store: Store, goal_id: int) -> dict:
    row = store.db.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if row is None:
        raise ValueError(f"No goal {goal_id}")
    return dict(row)


def set_status(config: Config, goal_id: int, status: str) -> dict:
    """Close a goal (closed), or open it again (open)."""
    if status not in ("open", "closed"):
        raise ValueError("A goal can be closed or opened again")
    store = Store(config.db_path)
    try:
        _goal(store, goal_id)
        store.db.execute("UPDATE goals SET status = ?, done_at = ? WHERE id = ?",
                         (status, now() if status == "closed" else None, goal_id))
        store.clear_in_focus()
        store.commit()
        return {"status": status}
    finally:
        store.close()


# --- measured progress --------------------------------------------------------------------------------------------

def measured(store: Store, measure: dict) -> tuple[bool | None, str | None]:
    """Whether the latest Resilience measure shows the goal met, and the item's value: (None, None) when the part
    could not be measured. Met when no item of that name notes an issue: its value is within the gate, or the item is
    gone (no weak cryptography left)."""
    row = store.db.execute("SELECT parts FROM resilience ORDER BY ts DESC, rowid DESC LIMIT 1").fetchone()
    part = json.loads(row["parts"]).get(measure.get("part"), {}) if row else {}
    if part.get("score") is None:
        return None, None
    items = [i for i in part.get("items", []) if i.get("name") == measure.get("item")]
    return not any(i.get("issue") for i in items), (items[0]["value"] if items else None)


def settle(config: Config) -> list[int]:
    """Bring each open measured goal's progress up to date, and mark those met. Returns the goals met now."""
    store = Store(config.db_path)
    try:
        met_now = []
        for goal in store.db.execute("SELECT id, measure FROM goals WHERE status = 'open' AND measure IS NOT NULL").fetchall():
            met, value = measured(store, json.loads(goal["measure"]))
            if met is None:
                continue
            store.db.execute("UPDATE goals SET progress = ? WHERE id = ?", (value, goal["id"]))
            if met:
                store.db.execute("UPDATE goals SET status = 'met', done_at = ? WHERE id = ?", (now(), goal["id"]))
                met_now.append(goal["id"])
        if met_now:
            store.clear_in_focus()
        store.commit()
        return met_now
    finally:
        store.close()


# --- steps towards a goal -----------------------------------------------------------------------------------------

def _steps(requests: list[dict], goal_id: int) -> list[dict]:
    """The feature requests made as steps towards the goal, oldest first."""
    return sorted((r for r in requests if r.get("goal_id") == goal_id), key=lambda r: r["id"])


def step_text(goal: dict) -> str:
    """What the person reads on a step Senti suggested: one line. How to plan it goes to the planner (step_brief)."""
    return f"Next step towards the goal: {goal['text']}"


def step_brief(config: Config, goal_id: int, wanted_id: int) -> str:
    """For the planner of a step towards a goal: where the goal stands, the steps done, and to plan only the next one,
    with no questions and no summary (Senti suggested the step; nobody waits to answer)."""
    store = Store(config.db_path)
    try:
        goal = _goal(store, goal_id)
    finally:
        store.close()
    done = [s for s in _steps(wanted.requests(config), goal_id) if s["state"] == "done" and s["id"] != wanted_id]
    progress = (goal.get("progress") or "").strip().rstrip(".")
    return ((f"Where it stands now: {progress}.\n" if progress else "")
            + ("Steps done so far:\n" + "".join(f"- {s['text'].splitlines()[0][:300]}\n" for s in done) if done else "")
            + "Plan only the next step: the change that moves furthest towards the goal while fitting in one to three "
              "commits, each leaving the service working. Senti suggests the step after once this one is done.")


def suggest_step(config: Config, goal_id: int) -> int:
    """Add the next step towards the goal as a feature request, and start planning it. Refused while the goal is not
    open, or a step towards it is not done yet (planned, being built, waiting or stopped)."""
    requests = wanted.requests(config)
    store = Store(config.db_path)
    try:
        goal = _goal(store, goal_id)
        if goal["status"] != "open":
            raise ValueError(f"The goal is {goal['status']}")
        steps = _steps(requests, goal_id)
        if pending := next((s for s in steps if s["state"] != "done"), None):
            raise ValueError(f"Feature request {pending['id']}, a step towards it, is not done yet")
        wanted_id = wanted.add(config, step_text(goal), goal_id=goal_id)
        store.db.execute("UPDATE goals SET step_at = ? WHERE id = ?", (now(), goal_id))
        store.commit()
    finally:
        store.close()
    try:
        wanted.start_planning(config, wanted_id)
    except ValueError as e:
        logger.warning("Could not plan feature request %s: %s", wanted_id, e)
    return wanted_id


def suggest_daily(config: Config) -> int | None:
    """At most once a STEP_SECONDS: a step towards the open goal that waited longest, of those with no step pending."""
    if unavailable_reason(config, scheduled=False):
        return None
    store = Store(config.db_path)
    try:
        if now() - int(store.get_state(STEP_AT, 0)) < STEP_SECONDS:
            return None
        waiting = [dict(r) for r in store.db.execute(
            "SELECT id FROM goals WHERE status = 'open' ORDER BY COALESCE(step_at, 0), id")]
    finally:
        store.close()
    if not waiting:
        return None
    requests = wanted.requests(config)
    for goal in waiting:
        if any(s["state"] != "done" for s in _steps(requests, goal["id"])):
            continue
        wanted_id = suggest_step(config, goal["id"])
        store = Store(config.db_path)
        try:
            store.set_state(STEP_AT, now())
            store.commit()
        finally:
            store.close()
        return wanted_id
    return None


def check(config: Config) -> None:
    """Settle measured goals, then suggest the day's step. Run by the Resilience loop, for every instance."""
    settle(config)
    suggest_daily(config)


# --- the page -----------------------------------------------------------------------------------------------------

def view(config: Config) -> list[dict]:
    """Every goal on the instance, open ones first, each with its steps."""
    requests = wanted.requests(config)
    store = Store(config.db_path)
    try:
        rows = [dict(r) for r in store.db.execute(
            "SELECT * FROM goals ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, id DESC")]
    finally:
        store.close()
    for goal in rows:
        goal["measure"] = json.loads(goal["measure"]) if goal["measure"] else None
        goal["steps"] = [{"id": s["id"], "text": s["text"], "plan": s.get("plan"), "state": s["state"], "ts": s["ts"]}
                         for s in _steps(requests, goal["id"])]
    return rows
