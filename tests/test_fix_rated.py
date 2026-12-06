import pytest

from senti import fixer
from senti.store import Store


def finding(key, impact=3):
    return {
        "key": key, "title": f"Problem {key}", "category": "bug", "signature_ids": [], "evidence": "e",
        "hypothesis": "h", "files": [], "suggested_fix": "f", "impact": impact, "confidence": 0.8, "effort": 1,
        "trend": "stable",
    }


@pytest.fixture
def rated(config, monkeypatch):
    """a: Relevant, b: Important (lower priority), c: Urgent then Dismiss, d: Important then Skip for now,
    e: not rated, f: Relevant but fixed, g: Urgent but Fix this already failed."""
    monkeypatch.setattr(fixer, "start", lambda config: None)
    store = Store(config.db_path)
    ids = {}
    for key, impact in (("a", 5), ("b", 1), ("c", 3), ("d", 3), ("e", 3), ("f", 3), ("g", 3)):
        ids[key] = store.upsert_finding(finding(key, impact))
    for key, verdicts in (("a", ["relevant"]), ("b", ["important"]), ("c", ["urgent", "dismissed"]),
                          ("d", ["important", "later"]), ("f", ["relevant", "fixed"]), ("g", ["urgent"])):
        for verdict in verdicts:
            store.add_feedback(ids[key], verdict, None, 7)
    store.db.execute("UPDATE findings SET fix_status = 'failed' WHERE id = ?", (ids["g"],))
    store.commit()
    store.close()
    return ids


def test_only_rated_findings_never_tried_are_fixed_most_urgent_first(config, rated):
    store = Store(config.db_path)
    assert fixer.rated_to_fix(store) == [rated["b"], rated["a"]]  # Important before Relevant, whatever the priority
    assert fixer.rated_to_fix(store, "important") == [rated["b"]]
    assert fixer.rated_to_fix(store, "urgent") == []  # c was dismissed, g already tried
    store.close()


def test_fix_all_of_one_rating_queues_only_those_with_tests(config, rated):
    assert fixer.queue_rated(config, "relevant") == {"queued": 1}
    store = Store(config.db_path)
    queued = store.db.execute("SELECT id, fix_tests FROM findings WHERE fix_status = 'queued'").fetchall()
    store.close()
    assert [tuple(r) for r in queued] == [(rated["a"], 1)]
    assert fixer.queue_rated(config, "important") == {"queued": 1}
    assert fixer._next(config) == rated["b"]  # Important before Relevant
    assert fixer.queue_rated(config, "relevant") == {"queued": 0}  # already queued


def test_fix_all_without_tests_queues_them_without_tests(config, rated):
    assert fixer.queue_rated(config, "important", tests=False) == {"queued": 1}
    store = Store(config.db_path)
    queued = store.db.execute("SELECT id, fix_tests FROM findings WHERE fix_status = 'queued'").fetchall()
    store.close()
    assert [tuple(r) for r in queued] == [(rated["b"], 0)]


def test_where_a_finding_came_from_is_read_from_its_key_or_origin():
    from senti.store import source_of
    assert source_of("sonar:abc", None) == "sonarcloud"
    assert source_of("build:main", None) == "build"
    assert source_of("image:CVE-1", None) == "image"
    assert source_of("auth-null-check", "code") == "code"
    assert source_of("slow-accounts", None) == "analyst"


def test_fix_all_from_sonarcloud_queues_only_its_findings_never_tried(config, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    store = Store(config.db_path)
    sonar_high = store.upsert_finding(finding("sonar:1", 5))
    sonar_low = store.upsert_finding(finding("sonar:2", 1))
    sonar_dismissed = store.upsert_finding(finding("sonar:3"))
    sonar_tried = store.upsert_finding(finding("sonar:4"))
    analyst = store.upsert_finding(finding("logs"))
    store.add_feedback(sonar_dismissed, "dismissed", None, 7)
    store.db.execute("UPDATE findings SET fix_status = 'failed' WHERE id = ?", (sonar_tried,))
    store.commit()
    assert fixer.from_to_fix(store, "sonarcloud") == [sonar_high, sonar_low]  # rated or not, highest priority first
    store.close()
    assert fixer.queue_rated(config, None, tests=False, source="sonarcloud") == {"queued": 2}
    store = Store(config.db_path)
    queued = store.db.execute("SELECT id FROM findings WHERE fix_status = 'queued' ORDER BY id").fetchall()
    store.close()
    assert [r[0] for r in queued] == [sonar_high, sonar_low]
    assert analyst not in [r[0] for r in queued]


def test_fix_all_of_one_rating_follows_the_from_filter(config, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    store = Store(config.db_path)
    sonar = store.upsert_finding(finding("sonar:1"))
    analyst = store.upsert_finding(finding("logs"))
    for finding_id in (sonar, analyst):
        store.add_feedback(finding_id, "urgent", None, 7)
    store.commit()
    assert fixer.rated_to_fix(store, "urgent", "sonarcloud") == [sonar]
    assert set(fixer.rated_to_fix(store, "urgent")) == {sonar, analyst}
    store.close()
