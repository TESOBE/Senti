import json
from dataclasses import replace

import pytest

from senti import scoring
from senti.store import DEFAULT_WEIGHTS, FOCUS_WEIGHT, Store, priority_of, priority_parts

from test_web import finding, request, serving


def priority_of_key(config, key):
    store = Store(config.db_path)
    try:
        return store.db.execute("SELECT priority FROM findings WHERE key = ?", (key,)).fetchone()["priority"]
    finally:
        store.close()


def test_the_default_weights_give_the_priority_senti_always_worked_out():
    assert priority_of(4, 0.8, 2, "rising") == round(4 * 0.8 * 1.3 / 2, 3)
    assert priority_of(4, 0.8, 2, "rising", in_focus=True, weights=DEFAULT_WEIGHTS) == round(4 * 0.8 * 1.3 / 2 * FOCUS_WEIGHT, 3)


def test_a_weight_of_nought_leaves_a_part_out_and_two_counts_it_twice_over():
    weights = {**DEFAULT_WEIGHTS, "effort": 0, "impact": 2}
    assert priority_of(3, 1, 5, "stable", weights=weights) == 9


def test_saving_weights_works_out_every_findings_priority_again_on_every_instance(config, tmp_path):
    staging = replace(config, name="staging", db_path=str(tmp_path / "staging.db"))
    for c in (config, staging):
        store = Store(c.db_path)
        store.upsert_finding(finding("small", (1, 1, 1, "stable")))
        store.upsert_finding(finding("large", (5, 1, 5, "stable")))
        store.add_item_finding("feature", 900, "A feature request has no priority")  # left alone, not divided by 0
        store.commit()
        store.close()
    assert priority_of_key(staging, "small") == priority_of_key(staging, "large") == 1
    weights = {**scoring.get([config]), "effort": 0}
    scoring.save([config, staging], weights)
    assert priority_of_key(staging, "large") == 5 and priority_of_key(config, "small") == 1
    assert scoring.get([staging])["effort"] == 0
    assert set(scoring.get([staging])) == set(DEFAULT_WEIGHTS)  # a weight no longer known is never shown or sent back
    store = Store(config.db_path)
    store.upsert_finding(finding("later", (2, 1, 4, "stable")))  # a finding made later uses the saved weights
    store.commit()
    store.close()
    assert priority_of_key(config, "later") == 2


def test_the_parts_of_a_priority_give_the_same_number_as_the_priority():
    weights = {**DEFAULT_WEIGHTS, "effort": 2, "ease_easy": 1.7}
    worked = priority_parts(4, 0.8, 2, "rising", True, "easy", True, True, weights)
    assert worked["priority"] == priority_of(4, 0.8, 2, "rising", True, "easy", True, True, weights)
    shown = {p["key"]: p for p in worked["parts"]}
    assert list(shown) == ["impact", "confidence", "effort", "trend", "easy_to_attempt", "obscurity_only", "in_focus"]
    assert shown["effort"]["weight"] == 2 and shown["effort"]["factor"] == 4 and shown["effort"]["divides"]
    assert shown["easy_to_attempt"]["factor"] == 1.7 and shown["easy_to_attempt"]["name"] == "Easy to attempt"
    assert shown["trend"]["weight_key"] == "trend_rising" and shown["trend"]["says"].endswith(".")
    product = 1
    for p in worked["parts"]:
        product = product / p["factor"] if p["divides"] else product * p["factor"]
    assert round(product, 3) == worked["priority"]


def test_each_part_says_its_best_and_the_priority_its_highest_for_the_chart():
    weights = {**DEFAULT_WEIGHTS, "impact": 2, "trend_rising": 1.3, "ease_very_easy": 2, "in_focus": 3}
    worked = priority_parts(3, 0.5, 2, "new", True, "harder", True, False, weights)
    best = {p["key"]: p["best"] for p in worked["parts"]}
    assert best == {"impact": 25, "confidence": 1, "effort": 1, "trend": 1.5, "easy_to_attempt": 2, "obscurity_only": 1}
    assert worked["highest"] == 25 * 1.5 * 2  # the default new trend (1.5) is the highest; no focus, as not in focus
    assert worked["priority"] < worked["highest"]
    from_code = priority_parts(3, 0.5, 2, "new", False, None, False, True, weights)
    assert from_code["highest"] == 25 * 2 * 3  # no trend for a finding from the code; easy to attempt at its best


def test_the_parts_that_do_not_apply_to_a_finding_are_left_out():
    worked = priority_parts(3, 1, 1, "new", from_logs=False)  # found in the code: no trend, ease, obscurity or focus
    assert [p["key"] for p in worked["parts"]] == ["impact", "confidence", "effort"] and worked["priority"] == 3


def test_the_findings_api_says_how_each_priority_was_worked_out(config):
    store = Store(config.db_path)
    store.upsert_finding(finding("one"))
    store.add_item_finding("feature", 900, "A feature request has no priority")
    store.commit()
    store.close()
    port, stop = serving([config])
    try:
        shown = json.loads(request(port, "GET", "/api/findings")[1])
        one = next(f for f in shown if f["key"] == "one")
        assert one["priority_worked"]["priority"] == one["priority"] == priority_of(4, 0.8, 1, "rising")
        assert {p["key"] for p in one["priority_worked"]["parts"]} == {"impact", "confidence", "effort", "trend"}
        assert all(f["priority_worked"] is None for f in shown if f["kind"] != "finding")
        page = request(port, "GET", "/grid")[1].decode()
        assert '<div id="prio-pop" role="dialog"' in page and 'id="d-priority" class="prio-why"' in page
        for listens in ("'mouseenter', () => showPrio(anchor)", "'focus', () => showPrio(anchor)",
                        "'mouseleave', hidePrioSoon", "anchor.addEventListener('click'"):
            assert listens in page
        assert "e.key !== 'Escape' || $('prio-pop').hidden" in page  # Escape closes it
        assert "el('a', { href: '/settings'" in page and "explainsPriority(el('span'" in page
    finally:
        stop()


@pytest.mark.parametrize("weights", [None, {"impact": 1},{**DEFAULT_WEIGHTS, "impact": 9},
                                     {**DEFAULT_WEIGHTS, "in_focus": "high"}, {**DEFAULT_WEIGHTS, "obscurity_only": True}])
def test_weights_must_each_be_sent_within_their_range(config, weights):
    with pytest.raises(ValueError):
        scoring.save([config], weights)


def test_the_settings_page_shows_and_saves_the_weights(config):
    store = Store(config.db_path)
    store.upsert_finding(finding("one"))
    store.commit()
    store.close()
    port, stop = serving([config])
    try:
        status, page = request(port, "GET", "/settings")
        assert status == 200 and b"<title>Senti Settings</title>" in page
        status, data = request(port, "GET", "/api/scoring")
        shown = json.loads(data)
        assert shown["weights"] == DEFAULT_WEIGHTS and {s["key"] for s in shown["sliders"]} == set(DEFAULT_WEIGHTS)
        assert shown["examples"][0]["title"] == "Problem one"
        status, data = request(port, "POST", "/api/scoring", {"weights": {**DEFAULT_WEIGHTS, "trend_rising": 2}},
                               {"Content-Type": "application/json"})
        assert status == 200 and json.loads(data)["examples"][0]["priority"] == priority_of(4, 0.8, 1, "rising",
                                                                                          weights={"trend_rising": 2})
        status, data = request(port, "POST", "/api/scoring", {"weights": {"impact": 1}},
                               {"Content-Type": "application/json"})
        assert status == 400 and "Send a value for each" in json.loads(data)["error"]
    finally:
        stop()
