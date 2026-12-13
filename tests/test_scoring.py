import json
from dataclasses import replace

import pytest

from senti import scoring
from senti.store import DEFAULT_WEIGHTS, FOCUS_WEIGHT, Store, priority_of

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


@pytest.mark.parametrize("weights", [None, {"impact": 1}, {**DEFAULT_WEIGHTS, "impact": 9},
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
