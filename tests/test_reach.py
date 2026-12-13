import dataclasses
import sqlite3

from senti import fixer, reach
from senti.store import EASES, OBSCURITY_ONLY_WEIGHT, Store, priority_of


def finding(store, key, impact=5, signature_ids=(), trend="stable", **judged):
    return store.upsert_finding({"key": key, "title": "t", "category": "security", "signature_ids": list(signature_ids),
                                 "evidence": "e", "hypothesis": "h", "files": [], "suggested_fix": "f", "impact": impact,
                                 "confidence": 1, "effort": 1, "trend": trend, **judged})


def answer(ease, obscurity):
    return lambda c, text, budget: (None, f"Easy to attempt: {ease}, why\nProtected only by obscurity: {obscurity}, why")


def test_how_easy_a_problem_is_to_attempt_orders_the_fixes(config, monkeypatch):
    store = Store(config.db_path)
    admin, anyone = finding(store, "admin"), finding(store, "anyone", impact=2)
    store.commit()
    store.close()
    assert reach.unjudged(config) == [admin, anyone]
    monkeypatch.setattr(reach, "ask", answer("hard", "no"))
    assert reach.judge(config, admin) == ("hard", False)
    monkeypatch.setattr(reach, "ask", answer("easy", "yes"))
    assert reach.judge(config, anyone) == ("easy", True)
    store = Store(config.db_path)
    priority = dict(store.db.execute("SELECT id, priority FROM findings"))
    assert priority[admin] == round(5 * EASES["hard"][1], 3)
    assert priority[anyone] == round(2 * EASES["easy"][1] * OBSCURITY_ONLY_WEIGHT, 3)
    assert priority[anyone] > priority[admin]  # any login, though only obscurity protects it, comes before admin only
    finding(store, "admin")  # the analyst records it again, not saying: the judgement stays
    assert store.db.execute("SELECT easy_to_attempt FROM findings WHERE id = ?", (admin,)).fetchone()[0] == "hard"
    store.db.execute("UPDATE findings SET fix_status = 'queued', fix_at = 1")
    store.commit()
    store.close()
    assert reach.unjudged(config) == []
    assert fixer._next(config) == anyone  # Fix this takes the most important first


def test_an_answer_missing_either_line_is_not_kept(config, monkeypatch):
    store = Store(config.db_path)
    number = finding(store, "half")
    store.commit()
    store.close()
    monkeypatch.setattr(reach, "ask", lambda c, text, budget: (None, "Easy to attempt: easy, any login"))
    assert reach.judge(config, number) is None
    assert reach.unjudged(config) == [number]


def test_the_question_names_the_service_and_gives_its_notes(config, monkeypatch):
    config = dataclasses.replace(config, service_notes="User ids are not secrets here.")
    store = Store(config.db_path)
    number = finding(store, "with notes")
    store.commit()
    store.close()
    asked = []
    monkeypatch.setattr(reach, "ask", lambda c, text, budget: (asked.append(text), answer("easy", "no")(c, text, budget))[1])
    reach.judge(config, number)
    assert f"A problem found in {config.service}." in asked[0] and "User ids are not secrets here." in asked[0]
    assert "user ids and customer ids are not secrets" in asked[0]  # the OBP-API kind's note


def test_the_analyst_can_say_both_and_a_wrong_level_is_refused(config):
    store = Store(config.db_path)
    number = finding(store, "said", easy_to_attempt="very_easy", obscurity_only=False)
    row = store.db.execute("SELECT easy_to_attempt, obscurity_only, priority FROM findings WHERE id = ?", (number,)).fetchone()
    assert tuple(row) == ("very_easy", 0, round(5 * EASES["very_easy"][1], 3))
    try:
        finding(store, "wrong", easy_to_attempt="trivial")
        raise AssertionError("a level that does not exist was accepted")
    except ValueError:
        pass
    store.close()


def test_the_trend_counts_only_for_a_problem_seen_in_log_messages():
    assert priority_of(4, 1, 1, "new", from_logs=False) == 4
    assert priority_of(4, 1, 1, "new", from_logs=True, weights={"trend_new": 0.3}) == 1.2


def test_a_finding_from_the_code_is_not_held_back_by_its_trend(config):
    store = Store(config.db_path)
    store.set_weights({"trend_new": 0.3}, saved_at=1)
    code, logs = finding(store, "code", trend="new"), finding(store, "logs", trend="new", signature_ids=["abc"])
    priority = dict(store.db.execute("SELECT id, priority FROM findings"))
    store.close()
    assert priority == {code: 5, logs: 1.5}


def test_an_old_database_drops_the_old_judgements_to_judge_them_again(config):
    store = Store(config.db_path)
    number = finding(store, "old", trend="new")
    store.commit()
    store.close()
    db = sqlite3.connect(config.db_path)  # as a database made before Easy to attempt: its column, and its priorities
    db.execute("ALTER TABLE findings DROP COLUMN easy_to_attempt")
    db.execute("ALTER TABLE findings DROP COLUMN obscurity_only")
    db.execute("ALTER TABLE findings ADD COLUMN hard_to_reach INTEGER")
    db.execute("UPDATE findings SET hard_to_reach = 1, priority = 0.45")
    db.commit()
    db.close()
    store = Store(config.db_path)
    columns = {r[1] for r in store.db.execute("PRAGMA table_info(findings)")}
    priority = store.db.execute("SELECT priority FROM findings WHERE id = ?", (number,)).fetchone()[0]
    store.close()
    assert "hard_to_reach" not in columns and {"easy_to_attempt", "obscurity_only"} <= columns
    assert priority == 5  # worked out again: no trend for a finding from the code, and not judged yet
    assert reach.unjudged(config) == [number]
