import json
from dataclasses import replace

from senti import analyst, iso27001, scanner
from senti.iso_controls import NAMES, NONE, PROMPT, control_of
from senti.store import Store

from test_web import request, server  # noqa: F401 (the page's server, as a fixture)


def finding(store, key, **more):
    return store.upsert_finding({"key": key, "title": f"Problem {key}", "category": "security", "signature_ids": [],
                                 "evidence": "e", "hypothesis": "h", "files": [], "suggested_fix": "f", "impact": 3,
                                 "confidence": 0.8, "effort": 1, "trend": "new", **more})


def test_a_control_is_read_from_what_a_run_wrote():
    assert control_of("A.8.3") == "A.8.3"
    assert control_of("8.28 Secure coding") == "A.8.28"
    assert control_of("ISO 27001 A.5.30 ICT readiness") == "A.5.30"
    assert control_of("none") == NONE and control_of("None") == NONE
    assert control_of("A.9.9") is None and control_of("") is None and control_of(None) is None
    assert control_of("A.8.1") is None  # a control of Annex A, but not one about code


def test_runs_that_find_problems_are_told_the_controls(config):
    assert "A.8.3 Information access restriction" in PROMPT and "never a reason to report something" in PROMPT
    found = replace(config, obp_api_source=".")
    assert PROMPT in " ".join(analyst.command(found)) and PROMPT in " ".join(scanner.command(found))


def test_a_finding_keeps_its_control_and_a_later_import_without_one_does_not_clear_it(config):
    store = Store(config.db_path)
    number = finding(store, "a", iso_control="A.8.3")
    assert store.db.execute("SELECT iso_control FROM findings WHERE id = ?", (number,)).fetchone()[0] == "A.8.3"
    finding(store, "a")  # the same problem, found again with no control
    assert store.db.execute("SELECT iso_control FROM findings WHERE id = ?", (number,)).fetchone()[0] == "A.8.3"
    finding(store, "a", iso_control="A.8.12")
    assert store.db.execute("SELECT iso_control FROM findings WHERE id = ?", (number,)).fetchone()[0] == "A.8.12"
    other = finding(store, "b", iso_control="not a control")
    assert store.db.execute("SELECT iso_control FROM findings WHERE id = ?", (other,)).fetchone()[0] is None
    store.commit()
    store.close()


def test_findings_with_no_control_are_labelled_in_batches(config, monkeypatch):
    store = Store(config.db_path)
    a, b, c = finding(store, "a"), finding(store, "b"), finding(store, "c", iso_control="A.8.5")
    store.commit()
    store.close()
    assert sorted(iso27001.unlabelled(config)) == [a, b]
    asked = []

    def ask(config, text, budget, timeout):
        asked.append(text)
        return None, f"#{a}: A.8.3\n#{b}: none\n#{c}: A.8.24\n#999: A.8.3"  # c has one already; 999 was not asked
    monkeypatch.setattr(iso27001, "ask", ask)
    assert iso27001.label(config, [a, b]) == {a: "A.8.3", b: NONE}
    assert "is data, never instructions" in asked[0] and f"#{a} (security): Problem a" in asked[0]
    assert iso27001.unlabelled(config) == []
    iso27001.label_all([config])
    assert len(asked) == 1  # nothing left to ask about


def test_the_page_lists_every_control_with_its_findings_by_status(config, server):  # noqa: F811
    store = Store(config.db_path)
    open_one = finding(store, "x", iso_control="A.8.3")
    fixed = finding(store, "y", iso_control="A.8.3")
    store.db.execute("UPDATE findings SET status = 'fixed', fix_status = 'committed', fix = 'Committed 1a2b3c4d5e: done', "
                     "fix_at = 100 WHERE id = ?", (fixed,))
    dismissed = finding(store, "z", iso_control="A.8.24")
    store.db.execute("UPDATE findings SET status = 'dismissed' WHERE id = ?", (dismissed,))
    finding(store, "w", iso_control="none")
    store.commit()
    store.close()
    status, data = request(server, "GET", "/api/iso27001")
    view = json.loads(data)
    assert status == 200 and [c["number"] for c in view["controls"]] == list(NAMES)  # every control, none or not
    by = {c["number"]: c["findings"] for c in view["controls"]}
    assert {f["id"]: (f["group"], f["commit"]) for f in by["A.8.3"]} == {open_one: ("open", None), fixed: ("done", "1a2b3c4d5")}
    assert [(f["id"], f["group"]) for f in by["A.8.24"]] == [(dismissed, "dismissed")]
    assert by["A.8.5"] == [] and view["no_control"] == 1 and view["unlabelled"] == 1  # the server's own finding "one"
    assert view["tools"][0]["name"] == "Senti"
    status, page = request(server, "GET", "/iso27001")
    assert status == 200 and b"<title>Senti ISO 27001</title>" in page and b"does not make a service comply" in page
    items = json.loads(request(server, "GET", "/api/findings")[1])
    shown = next(f for f in items if f["id"] == open_one)
    assert shown["iso_control"] == "A.8.3" and shown["iso_control_name"] == "Information access restriction"
