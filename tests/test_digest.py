from dataclasses import replace

import pytest

from senti import digest as digest_module
from senti.digest import NotReady, top_up, write_digest
from senti.kinds import kind_of
from senti.signatures import parse_line, signature_of
from senti.store import Store, priority_of
from senti.summary import counter_delta

OBP = kind_of("obp-api")

BASE = 1_790_000_000


def finding(key, impact=4, confidence=0.8, effort=1, trend="rising", signature_ids=()):
    return {
        "key": key, "title": f"Problem {key}", "category": "bug", "signature_ids": list(signature_ids),
        "evidence": "e", "hypothesis": "h", "files": ["a.scala:1"], "suggested_fix": "f",
        "impact": impact, "confidence": confidence, "effort": effort, "trend": trend,
    }


@pytest.fixture
def store(config):
    s = Store(config.db_path)
    yield s
    s.close()


def watch(store, hours, start=BASE):
    for i in range(int(hours * 30) + 1):  # a poll every 2 minutes
        store.db.execute("INSERT INTO polls (ts, source, ok) VALUES (?, 'log:error', 1)", (start + i * 120,))


@pytest.fixture
def at(monkeypatch):
    def set_now(ts):
        monkeypatch.setattr(digest_module, "now", lambda: ts)
    return set_now


def test_priority():
    assert priority_of(4, 0.5, 2, "stable") == 1.0
    assert priority_of(4, 0.5, 2, "new") == 1.5


def test_refuses_before_enough_watching(store, config, tmp_path, at):
    watch(store, 2)
    at(BASE + 2 * 3600)
    with pytest.raises(NotReady):
        write_digest(store, config, str(tmp_path / "d"))


def test_top_findings_only_and_never_repeated(store, config, tmp_path, at):
    for key in "abcde":
        store.upsert_finding(finding(key))
    store.upsert_finding(finding("weak", impact=1, confidence=0.3))  # priority below the threshold
    watch(store, 5)
    at(BASE + 5 * 3600)
    path = write_digest(store, config, str(tmp_path / "d"))
    text = open(path).read()
    assert text.count("## ") == 3
    assert "weak" not in text

    watch(store, 5, start=BASE + 5 * 3600)
    at(BASE + 10 * 3600)
    second = open(write_digest(store, config, str(tmp_path / "d2"))).read()
    assert second.count("## ") == 2  # only the two not yet suggested
    for key in "abc":
        assert f"`{key}`" not in second


def test_weekly_limit(store, config, tmp_path, at):
    config = replace(config, max_to_review=100)  # the weekly limit alone, without To review's most
    for key in "abcdefghijkl":
        store.upsert_finding(finding(key))
    t = BASE
    shown = 0
    for _ in range(5):
        watch(store, 5, start=t)
        t += 5 * 3600
        at(t)
        shown += open(write_digest(store, config, str(tmp_path / f"d{t}"))).read().count("## ")
    assert shown == config.max_per_week


def test_one_off_signature_is_not_suggested(store, config, tmp_path, at):
    config = replace(config, min_to_review=0)  # the digest's own rules alone, without To review's minimum
    sig = signature_of("error", parse_line("[2026-10-04 09:00:00Z] [t] [code.X] Boom", OBP), OBP)
    store.record_occurrence(sig, BASE, BASE, "raw")
    store.upsert_finding(finding("once", signature_ids=[sig.id]))
    watch(store, 5)
    at(BASE + 5 * 3600)
    text = open(write_digest(store, config, str(tmp_path / "d"))).read()
    assert "Nothing worth your attention" in text

    store.record_occurrence(sig, BASE + 3600, BASE + 3600, "raw")  # seen again, in another bucket
    watch(store, 5, start=BASE + 5 * 3600)
    at(BASE + 10 * 3600)
    assert "`once`" in open(write_digest(store, config, str(tmp_path / "d2"))).read()


def test_dismissed_hides_finding_and_signatures(store, config):
    sig = signature_of("error", parse_line("[2026-10-04 09:00:00Z] [t] [code.X] Boom", OBP), OBP)
    store.record_occurrence(sig, BASE, BASE, "raw")
    fid = store.upsert_finding(finding("x", signature_ids=[sig.id]))
    store.add_feedback(fid, "dismissed", "expected", config.snooze_days)
    store.upsert_finding(finding("x", impact=5))  # analyst reports it again
    row = store.db.execute("SELECT status FROM findings WHERE id = ?", (fid,)).fetchone()
    assert row["status"] == "dismissed"
    assert store.db.execute("SELECT status FROM signatures").fetchone()["status"] == "dismissed"


def test_counter_delta_handles_restart():
    points = [(10, "a", 100.0), (20, "a", 150.0), (30, "b", 20.0), (40, "b", 50.0)]
    assert counter_delta(points, 10, 40) == 50 + 20 + 30
    assert counter_delta(points, 25, 40) == 20 + 30


def test_to_review_holds_between_two_and_five_while_findings_worth_mentioning_wait(store, config, tmp_path, at):
    sig = signature_of("error", parse_line("[2026-10-04 09:00:00Z] [t] [code.X] Boom", OBP), OBP)
    store.record_occurrence(sig, BASE, BASE, "raw")
    store.upsert_finding(finding("once", signature_ids=[sig.id]))  # seen once: not worth mentioning
    store.upsert_finding(finding("weak", impact=1, confidence=0.3))  # below the threshold: nor this
    strong = store.upsert_finding(finding("strong", impact=5))
    good = store.upsert_finding(finding("good"))
    rated = store.upsert_finding(finding("rated"))
    store.add_feedback(rated, "important", None, 7)  # the person has seen it already
    at(BASE)
    # No digest yet, nor hours watched: the best two worth mentioning are suggested at once
    assert top_up(store, config) == [strong, good]
    assert top_up(store, config) == []  # two in To review already
    # One leaves To review (dismissed): nothing else is worth mentioning, so To review holds one
    store.add_feedback(strong, "dismissed", None, 7)
    assert top_up(store, config) == []
    status = dict(store.db.execute("SELECT key, status FROM findings"))
    assert status == {"once": "open", "weak": "open", "strong": "dismissed", "good": "suggested", "rated": "open"}


def test_a_digest_never_takes_to_review_above_five(store, config, tmp_path, at):
    config = replace(config, digest_size=10, max_per_week=50)
    for key in "abcdefgh":
        store.upsert_finding(finding(key))
    at(BASE)
    assert len(top_up(store, config)) == 2  # these do not count against the week
    watch(store, 5)
    at(BASE + 5 * 3600)
    text = open(write_digest(store, config, str(tmp_path / "d"))).read()
    assert text.count("## ") == 3  # 2 + 3 = 5 in To review
    watch(store, 5, start=BASE + 5 * 3600)
    at(BASE + 10 * 3600)
    assert "To review already holds 5" in open(write_digest(store, config, str(tmp_path / "d2"))).read()
