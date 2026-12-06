import json

import pytest

from senti import goals, resilience, wanted
from senti.context import service_context
from senti.store import Store, now
from test_fixer import cfg, trees  # noqa: F401 (fixtures)


@pytest.fixture
def quiet(monkeypatch):
    """Planning and Claude's availability, stood in for: the steps planned are listed."""
    planned = []
    monkeypatch.setattr(wanted, "start_planning", lambda config, wanted_id, note=None: planned.append(wanted_id))
    monkeypatch.setattr(goals, "unavailable_reason", lambda config, scheduled=False: None)
    return planned


def finish(cfg, wanted_id):
    """The person committed the step's only part: the feature request is done."""
    store = Store(cfg.db_path)
    try:
        store.db.execute("UPDATE wanted SET plan_status = 'planned' WHERE id = ?", (wanted_id,))
        store.db.execute("INSERT INTO wanted_parts (wanted_id, position, title, detail, fix_status) "
                         "VALUES (?, 1, 't', 'd', 'committed')", (wanted_id,))
        store.commit()
    finally:
        store.close()


def measured(cfg, commit, parts):
    store = Store(cfg.db_path)
    try:
        store.db.execute("INSERT INTO resilience (git_commit, ts, committed_at, score, parts) VALUES (?, ?, 1, 50, ?)",
                         (commit, now(), json.dumps(parts)))
        store.commit()
    finally:
        store.close()


def test_every_ai_run_is_told_the_open_goals(cfg):
    goal_id = goals.add(cfg, "No more Scala ABAC rules")
    assert "No more Scala ABAC rules" in service_context(cfg) and "in_focus" in service_context(cfg)
    goals.set_status(cfg, goal_id, "closed")
    assert "No more Scala ABAC rules" not in service_context(cfg)
    with pytest.raises(ValueError):
        goals.add(cfg, "  ")


def test_a_step_is_a_feature_request_and_the_next_waits_until_it_is_done(cfg, quiet):
    goal_id = goals.add(cfg, "Test coverage of 80 % or more")
    first = goals.suggest_step(cfg, goal_id)
    assert quiet == [first]
    step = next(r for r in wanted.requests(cfg) if r["id"] == first)
    assert step["goal_id"] == goal_id and "Test coverage of 80 % or more" in step["text"]
    with pytest.raises(ValueError, match="not done yet"):
        goals.suggest_step(cfg, goal_id)
    finish(cfg, first)
    second = goals.suggest_step(cfg, goal_id)
    assert "Steps done so far:\n- Next step towards the goal" in goals.step_brief(cfg, goal_id, second)  # for the planner
    assert [s["id"] for s in goals.view(cfg)[0]["steps"]] == [first, second]


def test_senti_suggests_one_step_a_day_to_the_goal_that_waited_longest(cfg, quiet):
    busy = goals.add(cfg, "First goal")
    goals.suggest_step(cfg, busy)  # by hand: its step is not done
    waiting = goals.add(cfg, "Second goal")
    made = goals.suggest_daily(cfg)
    assert next(r for r in wanted.requests(cfg) if r["id"] == made)["goal_id"] == waiting
    assert goals.suggest_daily(cfg) is None  # once a day
    store = Store(cfg.db_path)
    try:
        store.set_state(goals.STEP_AT, now() - goals.STEP_SECONDS)
        store.commit()
    finally:
        store.close()
    assert goals.suggest_daily(cfg) is None  # both have a step that is not done


def test_a_goal_from_a_resilience_issue_is_met_when_the_issue_is_gone(cfg, quiet):
    measured(cfg, "a1", {"coverage": resilience.coverage_part(None, cfg, 60.0)})
    found = resilience.view([cfg], cfg)["latest"]["parts"][0]["items"][0]["issue"]
    assert found["kind"] == "goal"
    made = resilience.address(cfg, found["key"], "goal", found["text"])
    goal = goals.view(cfg)[0]
    assert made == {"kind": "goal", "id": goal["id"]} and goal["measure"] == {"part": "coverage", "item": "Test coverage"}
    assert goals.settle(cfg) == [] and goals.view(cfg)[0]["progress"] == "60 %"
    measured(cfg, "a2", {"coverage": resilience.coverage_part(None, cfg, 85.0)})
    assert goals.settle(cfg) == [goal["id"]]
    assert goals.view(cfg)[0]["status"] == "met"
    with pytest.raises(ValueError, match="met"):
        goals.suggest_step(cfg, goal["id"])


def test_a_step_reads_as_one_line_and_its_plan_has_only_parts(cfg, quiet, monkeypatch):
    goal_id = goals.add(cfg, "Test coverage of 80 % or more")
    store = Store(cfg.db_path)
    store.db.execute("UPDATE goals SET progress = '62 %.' WHERE id = ?", (goal_id,))
    store.commit()
    store.close()
    step_id = goals.suggest_step(cfg, goal_id)
    step = next(r for r in wanted.requests(cfg) if r["id"] == step_id)
    assert step["text"] == "Next step towards the goal: Test coverage of 80 % or more"
    prompts = []
    plan = {"summary": "Long words about the plan.", "questions": ["Shall I?"],
            "parts": [{"title": "Test the account endpoints", "summary": "Adds tests.", "detail": "- In A.scala."}]}

    def run(command, *a, **k):
        prompts.append(" ".join(command))
        return None, 0.2, f"```json\n{json.dumps(plan)}\n```", None
    monkeypatch.setattr(wanted, "run_claude", run)
    wanted.plan(cfg, step_id)
    assert "How to plan this step:\nWhere it stands now: 62 %.\n" in prompts[0]  # one full stop, not two
    assert "ask no questions" in prompts[0]
    step = next(r for r in wanted.requests(cfg) if r["id"] == step_id)
    assert step["plan"] == "" and step["questions"] == [] and [p["title"] for p in step["parts"]] == ["Test the account endpoints"]


def test_a_step_towards_a_goal_is_called_a_goal_step(cfg, quiet):
    goal_id = goals.add(cfg, "Test coverage of 80 % or more")
    step_id = goals.suggest_step(cfg, goal_id)
    other = wanted.add(cfg, "Export the findings as CSV")
    store = Store(cfg.db_path)
    categories = {r["id"]: r["category"] for r in store.findings(every_kind=True)}
    store.close()
    assert categories == {step_id: "goal step", other: "feature request"}
    assert wanted.name_of({"goal_id": goal_id}) == "goal step" and wanted.name_of({"goal_id": None}) == "feature request"
