import json

import pytest

from senti import goals, items, resilience, wanted
from senti.store import Store, now
from test_fixer import cfg, trees  # noqa: F401 (fixtures)
from test_goals import quiet  # noqa: F401 (fixture)


def noticed(cfg, text, attachment=None):
    store = Store(cfg.db_path)
    try:
        noticed_id = store.add_noticed(text, "app.log" if attachment else None, attachment)
        store.commit()
        return noticed_id
    finally:
        store.close()


def observations(cfg):
    store = Store(cfg.db_path)
    try:
        return [dict(store.noticed_one(n["id"])) for n in store.noticed()]
    finally:
        store.close()


def test_an_observation_moves_to_a_feature_request_with_its_file_and_on_to_a_goal(cfg, quiet):
    noticed_id = noticed(cfg, "Exports would help", attachment="line 1\n")
    made = items.move(cfg, "noticed", noticed_id, "wanted")
    assert observations(cfg) == [] and quiet == [made["id"]]
    store = Store(cfg.db_path)
    try:
        row = store.db.execute("SELECT * FROM wanted WHERE id = ?", (made["id"],)).fetchone()
        assert (row["text"], row["attachment_name"], row["attachment"]) == ("Exports would help", "app.log", "line 1\n")
        store.db.execute("UPDATE wanted SET notes = ? WHERE id = ?", (json.dumps(["As CSV"]), made["id"]))
        store.commit()
    finally:
        store.close()
    goal = items.move(cfg, "wanted", made["id"], "goal")
    assert goal["kind"] == "goal" and goal["dropped"] == "app.log"  # a goal keeps no file
    assert [g["text"] for g in goals.view(cfg)] == ["Exports would help\n\nAdded later: As CSV"]
    assert not any(r["id"] == made["id"] for r in wanted.requests(cfg))
    back = items.move(cfg, "goal", goal["id"], "noticed")
    assert goals.view(cfg) == [] and observations(cfg)[0]["id"] == back["id"]
    with pytest.raises(ValueError, match="already"):
        items.move(cfg, "noticed", back["id"], "noticed")


def test_deleting_a_goal_keeps_its_steps_as_feature_requests(cfg, quiet):
    goal_id = goals.add(cfg, "Fewer allowlist entries")
    step = goals.suggest_step(cfg, goal_id)
    items.delete(cfg, "goal", goal_id)
    assert goals.view(cfg) == [] and next(r for r in wanted.requests(cfg) if r["id"] == step)["goal_id"] is None
    with pytest.raises(ValueError, match="No goal"):
        items.delete(cfg, "goal", goal_id)


def test_address_this_follows_a_move_and_comes_back_after_a_delete(cfg, quiet):
    store = Store(cfg.db_path)
    try:
        store.db.execute("INSERT INTO resilience (git_commit, ts, committed_at, score, parts) VALUES ('a', ?, 1, 50, ?)",
                         (now(), json.dumps({"coverage": resilience.coverage_part(None, cfg, 60.0)})))
        store.commit()
    finally:
        store.close()
    issue = lambda: resilience.view([cfg], cfg)["latest"]["parts"][0]["items"][0]["issue"]  # noqa: E731
    made = resilience.address(cfg, issue()["key"], "noticed", "Why is coverage low?")
    moved = items.move(cfg, "noticed", made["id"], "goal")
    assert issue()["addressed"] == {"kind": "goal", "id": moved["id"]}
    items.delete(cfg, "goal", moved["id"])
    assert issue()["addressed"] is None
