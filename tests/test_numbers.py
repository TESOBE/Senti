import sqlite3

from senti import numbers, wanted
from senti.store import Store
from test_fix_rated import finding


def test_findings_and_feature_requests_share_one_set_of_numbers_across_instances(tmp_path, monkeypatch):
    monkeypatch.delenv("SENTINEL_FIRST_NUMBER")  # from 500, as in use
    local, explorer = Store(str(tmp_path / "sentinel-local.db")), Store(str(tmp_path / "sentinel-explorer.db"))
    first = local.upsert_finding(finding("a"))
    second = explorer.upsert_finding(finding("a"))  # the same key on another instance: another number
    local.commit(), explorer.commit()
    assert (first, second) == (500, 501)
    assert local.upsert_finding(finding("a")) == 500  # found again: it keeps its number
    local.close(), explorer.close()


def test_the_numbers_start_above_every_number_in_use(tmp_path, monkeypatch, config):
    monkeypatch.delenv("SENTINEL_FIRST_NUMBER")
    old = sqlite3.connect(tmp_path / "sentinel-old.db")  # numbered before the counter, past 500
    old.execute("CREATE TABLE findings (id INTEGER PRIMARY KEY)")
    old.execute("INSERT INTO findings (id) VALUES (731)")
    old.commit()
    old.close()
    assert wanted.add(config, "Export the findings as CSV") == 732
    assert numbers.take() == 733


def test_feature_requests_and_observations_are_findings_of_their_own_kind(config):
    store = Store(config.db_path)
    observed = store.add_noticed("The accounts page is slow")
    store.commit()
    store.close()
    requested = wanted.add(config, "Export the findings as CSV\nWith a header line")
    store = Store(config.db_path)
    kinds = {r["id"]: (r["kind"], r["status"], r["title"], r["category"]) for r in store.findings(every_kind=True)}
    assert kinds[observed] == ("observation", "suggested", "The accounts page is slow", "observation")
    assert kinds[requested] == ("feature", "suggested", "Export the findings as CSV", "feature request")
    assert store.findings() == []  # never suggested, scored, learnt from or fixed
    store.close()
    wanted.remove(config, requested)
    store = Store(config.db_path)
    assert [r["id"] for r in store.findings(every_kind=True)] == [observed]
    store.close()


def test_fix_this_does_not_apply_to_a_feature_request(config):
    import pytest
    from senti import fixer
    requested = wanted.add(config, "Export the findings as CSV")
    with pytest.raises(ValueError, match="not a finding"):
        fixer.queue(config, requested)


def test_old_feature_requests_and_observations_get_new_numbers_and_keep_what_points_at_them(tmp_path, monkeypatch):
    path = str(tmp_path / "sentinel-local.db")
    store = Store(path)
    store.upsert_finding(finding("a"))  # finding #1
    store.db.execute("INSERT INTO wanted (id, ts, text) VALUES (1, 5, 'Export the findings')")  # numbered before
    store.db.execute("INSERT INTO wanted_parts (wanted_id, position, title, detail) VALUES (1, 1, 'Part', 'd')")
    store.db.execute("INSERT INTO probes (queued_at, status, wanted_id) VALUES (1, 'missed', 1)")
    store.db.execute("INSERT INTO noticed (id, ts, text) VALUES (1, 6, 'Slow page')")
    store.set_state("resilience-suggested:probe:1", 1)
    store.set_state("resilience-addressed:k", {"kind": "noticed", "id": 1})
    store.db.execute("ALTER TABLE findings DROP COLUMN kind")  # as a database from before kinds
    store.commit()
    store.close()
    store = Store(path)  # migrated on opening
    rows = {r["kind"]: r["id"] for r in store.findings(every_kind=True)}
    assert rows == {"finding": 1, "feature": 2, "observation": 3}
    assert store.db.execute("SELECT wanted_id FROM wanted_parts").fetchone()[0] == 2
    assert store.db.execute("SELECT wanted_id FROM probes").fetchone()[0] == 2
    assert store.db.execute("SELECT id FROM noticed").fetchone()[0] == 3
    assert store.get_state("resilience-suggested:probe:1") == 2
    assert store.get_state("resilience-addressed:k") == {"kind": "noticed", "id": 3}
    store.close()
    assert (tmp_path / "sentinel-local.db.before-kinds.bak").exists()


def test_the_page_shows_a_feature_request_in_to_review_then_with_its_part(config, monkeypatch):
    import json as json_module
    from senti import fixer, web
    plan = {"summary": "", "questions": [], "parts": [{"title": "Add the export", "summary": "Adds it.", "detail": "- A.scala"}]}
    monkeypatch.setattr(wanted, "run_claude", lambda *a, **k: (None, 0.1, f"```json\n{json_module.dumps(plan)}\n```", None))
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    requested = wanted.add(config, "Export the findings as CSV")
    store = Store(config.db_path)
    observed = store.add_noticed("The accounts page is slow")
    store.commit()
    shown = {f["id"]: f for f in web.findings(store, config)}
    assert (shown[requested]["status"], shown[requested]["fix_status"], shown[requested]["source"]) == ("suggested", None, "feature")
    assert shown[requested]["request"]["state"] == "planning"
    assert (shown[observed]["status"], shown[observed]["observation"]["text"]) == ("suggested", "The accounts page is slow")
    store.close()
    wanted.plan(config, requested)
    wanted.go(config, requested)
    store = Store(config.db_path)
    store.answer_noticed(observed, "It reads every account; a finding is raised.")
    store.commit()
    shown = {f["id"]: f for f in web.findings(store, config)}
    assert (shown[requested]["status"], shown[requested]["fix_status"]) == ("suggested", "queued")  # Queued, with its part
    assert shown[observed]["status"] == "acted"  # Done: the analyst looked into it
    store.close()
