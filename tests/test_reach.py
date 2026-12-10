import sqlite3

from senti import fixer, reach
from senti.store import HARD_TO_REACH_WEIGHT, Store


def finding(store, key, impact=5):
    return store.upsert_finding({"key": key, "title": "t", "category": "security", "signature_ids": [], "evidence": "e",
                                 "hypothesis": "h", "files": [], "suggested_fix": "f", "impact": impact,
                                 "confidence": 1, "effort": 1, "trend": "stable"})


def test_a_problem_that_is_hard_to_reach_comes_later(config, monkeypatch):
    store = Store(config.db_path)
    hard, open_ = finding(store, "hard"), finding(store, "open", impact=2)
    store.commit()
    store.close()
    assert reach.unjudged(config) == [hard, open_]
    monkeypatch.setattr(reach, "ask", lambda c, text, budget: (None, "Hard to reach: yes, a UUID nobody lists"))
    assert reach.judge(config, hard) is True
    monkeypatch.setattr(reach, "ask", lambda c, text, budget: (None, "Hard to reach: no, open to all"))
    assert reach.judge(config, open_) is False
    store = Store(config.db_path)
    priority = dict(store.db.execute("SELECT id, priority FROM findings"))
    assert priority[hard] == 5 * HARD_TO_REACH_WEIGHT and priority[open_] == 2  # the hard to reach one now comes after
    finding(store, "hard")  # the analyst records it again, not saying: the judgement stays
    assert store.db.execute("SELECT hard_to_reach FROM findings WHERE id = ?", (hard,)).fetchone()[0] == 1
    store.db.execute("UPDATE findings SET fix_status = 'queued', fix_at = 1")
    store.commit()
    store.close()
    assert fixer._next(config) == open_  # Fix this takes the most important first


def test_the_prompt_asks_about_more_than_a_guessed_id_and_names_the_service(config, monkeypatch):
    store = Store(config.db_path)
    number = finding(store, "admin only")
    store.commit()
    store.close()
    asked = []
    monkeypatch.setattr(reach, "ask", lambda c, text, budget: (asked.append(text), (None, "Hard to reach: yes, admins only"))[1])
    assert reach.judge(config, number) is True
    assert f"A problem found in {config.service}." in asked[0] and "rights an ordinary user does not get" in asked[0]


def test_an_old_database_keeps_a_yes_and_asks_a_no_again(config):
    store = Store(config.db_path)
    yes, no = finding(store, "yes"), finding(store, "no")
    store.set_hard_to_reach(yes, True)
    store.set_hard_to_reach(no, False)
    store.commit()
    store.close()
    db = sqlite3.connect(config.db_path)  # as a database made before the rename
    db.execute("ALTER TABLE findings RENAME COLUMN hard_to_reach TO needs_id")
    db.commit()
    db.close()
    store = Store(config.db_path)
    judged = dict(store.db.execute("SELECT id, hard_to_reach FROM findings"))
    store.close()
    assert judged == {yes: 1, no: None}


def test_a_database_given_the_old_column_again_by_a_senti_still_running_old_code_opens(config):
    store = Store(config.db_path)
    yes, again = finding(store, "yes"), finding(store, "again")
    store.set_hard_to_reach(yes, True)
    store.commit()
    store.close()
    db = sqlite3.connect(config.db_path)  # the old code adds its column back, and judges a finding in it
    db.execute("ALTER TABLE findings ADD COLUMN needs_id INTEGER")
    db.execute("UPDATE findings SET needs_id = 1 WHERE id = ?", (again,))
    db.commit()
    db.close()
    store = Store(config.db_path)
    judged = dict(store.db.execute("SELECT id, hard_to_reach FROM findings"))
    columns = {r[1] for r in store.db.execute("PRAGMA table_info(findings)")}
    store.close()
    assert judged == {yes: 1, again: 1} and "needs_id" not in columns
