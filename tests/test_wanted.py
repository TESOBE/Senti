import json

import pytest

from senti import fixer, wanted
from senti.store import Store
from test_fixer import cfg, new_finding, trees  # noqa: F401 (fixtures)
from test_history import git

PLAN = {"summary": "Adds a CSV export of the findings.", "questions": ["Should it include dismissed findings?"],
        "parts": [{"title": "Add the export function", "detail": "In A.scala, with a test."},
                  {"title": "Add the export button", "detail": "In B.scala."}]}


def planned(cfg, monkeypatch, plan=PLAN):
    monkeypatch.setattr(wanted, "run_claude", lambda *a, **k: (None, 0.4, f"Here it is.\n```json\n{json.dumps(plan)}\n```", None))
    wanted_id = wanted.add(cfg, "Export the findings as CSV")
    wanted.plan(cfg, wanted_id)
    return wanted_id


def builder(worktree, monkeypatch, answer="Built: it exports.\nTests: passed: ExportTest, 3 tests.\nCommit: Export the findings as CSV"):
    """Claude, building whichever part it is asked for: it writes the part's file."""
    def run(cmd, *args, **kwargs):
        text = cmd[2]
        name = "A.scala" if "This part, 1:" in text else "B.scala"
        (worktree / "obp-api/src" / name).write_text(f"built {name}\n")
        return None, 0.5, answer, None
    monkeypatch.setattr(wanted, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)


def request(cfg, wanted_id):
    return next(r for r in wanted.requests(cfg) if r["id"] == wanted_id)


def test_a_plan_is_kept_with_its_parts_and_questions(cfg, monkeypatch):
    wanted_id = planned(cfg, monkeypatch)
    shown = request(cfg, wanted_id)
    assert shown["state"] == "planned" and shown["plan"] == PLAN["summary"] and shown["questions"] == PLAN["questions"]
    assert [(p["position"], p["title"]) for p in shown["parts"]] == [(1, "Add the export function"), (2, "Add the export button")]


def test_an_answer_without_a_plan_is_reported_and_can_be_planned_again(cfg, monkeypatch):
    monkeypatch.setattr(wanted, "run_claude", lambda *a, **k: (None, 0.1, "I could not decide.", None))
    wanted_id = wanted.add(cfg, "Something")
    wanted.plan(cfg, wanted_id)
    shown = request(cfg, wanted_id)
    assert shown["state"] == "failed" and "no plan in JSON" in shown["plan_error"]


def test_each_part_is_built_staged_and_committed_before_the_next(cfg, trees, monkeypatch):
    source, worktree = trees
    wanted_id = planned(cfg, monkeypatch)
    builder(worktree, monkeypatch)
    assert wanted.go(cfg, wanted_id) == {"queued": 1}
    kind, part_id = fixer._next_item(cfg)
    assert kind == "part" and wanted.build(cfg, part_id) == "staged"
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == "obp-api/src/A.scala"
    assert request(cfg, wanted_id)["state"] == "waiting"
    assert fixer.waiting(cfg).startswith(f"part 1 of feature request #{wanted_id} is staged")
    assert fixer._next_item(cfg) is None  # part 2 waits until part 1 is committed
    assert wanted.commit(cfg, part_id)["fix_status"] == "committed"
    assert fixer.git(str(source), "log", "-1", "--format=%s") == "Export the findings as CSV"
    kind, second = fixer._next_item(cfg)
    assert (kind, second) != ("part", part_id) and wanted.build(cfg, second) == "staged"
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == "obp-api/src/B.scala"
    git(source, "commit", "-qm", "The export button")  # committed in the IDE, not on the page
    assert fixer.waiting(cfg) is None
    shown = request(cfg, wanted_id)
    assert shown["state"] == "done" and shown["parts"][1]["fix"].endswith("The export button")


def test_a_finding_queued_for_fix_this_goes_before_a_part(cfg, trees, monkeypatch):
    wanted_id = planned(cfg, monkeypatch)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    wanted.go(cfg, wanted_id)
    finding_id = new_finding(cfg)
    fixer.queue(cfg, finding_id)
    assert fixer._next_item(cfg) == ("finding", finding_id)


def test_discarding_a_part_stops_the_request_until_carry_on_with_a_note(cfg, trees, monkeypatch):
    source, worktree = trees
    wanted_id = planned(cfg, monkeypatch)
    builder(worktree, monkeypatch)
    wanted.go(cfg, wanted_id)
    part_id = wanted.next_part(cfg)
    wanted.build(cfg, part_id)
    with pytest.raises(ValueError, match="staged"):
        wanted.save_parts(cfg, wanted_id, [{"title": "Something else"}])  # the plan stays while a part is staged
    assert wanted.take_back(cfg, part_id) == {"fix_status": "discarded"}
    assert fixer.git(str(source), "status", "--porcelain") == ""
    assert request(cfg, wanted_id)["state"] == "stopped" and wanted.next_part(cfg) is None
    wanted.go(cfg, wanted_id, "Use a semicolon, not a comma")
    store = Store(cfg.db_path)
    comment = store.db.execute("SELECT comment, fix_status FROM wanted_parts WHERE id = ?", (part_id,)).fetchone()
    store.close()
    assert tuple(comment) == ("Use a semicolon, not a comma", "queued")


def test_a_part_whose_tests_did_not_pass_is_not_staged(cfg, trees, monkeypatch):
    source, worktree = trees
    wanted_id = planned(cfg, monkeypatch)
    builder(worktree, monkeypatch, "Built: it exports.\nTests: did not pass: ExportTest failed.\nCommit: Export")
    wanted.go(cfg, wanted_id)
    assert wanted.build(cfg, wanted.next_part(cfg)) == "failed"
    assert fixer.git(str(source), "status", "--porcelain") == ""
    assert request(cfg, wanted_id)["state"] == "stopped"


def test_planning_again_keeps_the_parts_already_committed(cfg, trees, monkeypatch):
    source, worktree = trees
    wanted_id = planned(cfg, monkeypatch)
    builder(worktree, monkeypatch)
    wanted.go(cfg, wanted_id)
    part_id = wanted.next_part(cfg)
    wanted.build(cfg, part_id)
    wanted.commit(cfg, part_id)
    store = Store(cfg.db_path)
    store.db.execute("UPDATE wanted_parts SET fix_status = NULL WHERE fix_status = 'queued'")  # not started yet
    store.commit()
    store.close()
    prompts = []
    again = {"summary": "The button, as a link.", "questions": [], "parts": [{"title": "Add an export link", "detail": "In B.scala."}]}
    monkeypatch.setattr(wanted, "run_claude", lambda cmd, *a, **k: (prompts.append(cmd[2]), (None, 0.2, json.dumps(again), None))[1])
    wanted.plan(cfg, wanted_id)
    assert "Already built and committed" in prompts[0] and "Add the export function" in prompts[0]
    shown = request(cfg, wanted_id)
    assert [(p["position"], p["title"], p["fix_status"]) for p in shown["parts"]] == [
        (1, "Add the export function", "committed"), (2, "Add an export link", None)]


def test_the_person_can_edit_reorder_and_remove_parts(cfg, monkeypatch):
    wanted_id = planned(cfg, monkeypatch)
    wanted.save_parts(cfg, wanted_id, [{"title": "  The button  first ", "detail": "B"}, {"title": "Then the function"}])
    assert [(p["position"], p["title"], p["detail"]) for p in request(cfg, wanted_id)["parts"]] == [
        (1, "The button first", "B"), (2, "Then the function", "")]
    with pytest.raises(ValueError, match="title"):
        wanted.save_parts(cfg, wanted_id, [{"title": " "}])


def test_each_part_keeps_a_plain_summary_for_the_person_apart_from_the_builders_detail(cfg, monkeypatch):
    plan = {**PLAN, "parts": [{"title": "Add the export", "summary": "Lets you  download the findings\n as a CSV file.",
                               "detail": "- In A.scala, add export().\n- Test it in ATest.scala."},
                              {"title": "Add the button", "detail": "In B.scala."}]}  # an older plan's part has no summary
    wanted_id = planned(cfg, monkeypatch, plan)
    first, second = request(cfg, wanted_id)["parts"]
    assert first["summary"] == "Lets you download the findings as a CSV file."
    assert first["detail"] == "- In A.scala, add export().\n- Test it in ATest.scala."
    assert second["summary"] is None and second["detail"] == "In B.scala."
    wanted.save_parts(cfg, wanted_id, [{"title": "Add the button", "summary": "A button for it.", "detail": "In B.scala."}])
    assert [(p["summary"], p["detail"]) for p in request(cfg, wanted_id)["parts"]] == [("A button for it.", "In B.scala.")]
    with pytest.raises(ValueError):
        wanted.save_parts(cfg, wanted_id, [{"title": "Add the button", "summary": ["not", "text"]}])


def test_the_planner_is_asked_for_a_summary_for_the_person_and_a_detail_for_the_builder():
    text = wanted.plan_prompt({"text": "Export the findings", "attachment": None, "attachment_name": None, "notes": None},
                              [], "", "/src")
    assert '"summary": "<one or two plain sentences for the person' in text and "for the builder" in text


def test_a_database_made_before_part_summaries_gets_the_column(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE wanted_parts (id INTEGER PRIMARY KEY, wanted_id INTEGER NOT NULL, position INTEGER NOT NULL, "
               "title TEXT NOT NULL, detail TEXT NOT NULL, comment TEXT, fix_status TEXT, fix TEXT, fix_at INTEGER, "
               "fix_message TEXT, fix_files TEXT, fix_patch TEXT)")
    db.commit()
    db.close()
    store = Store(path)
    try:
        assert "summary" in {r[1] for r in store.db.execute("PRAGMA table_info(wanted_parts)")}
    finally:
        store.close()


def test_the_page_adds_plans_and_starts_a_request(cfg, trees, monkeypatch):
    import threading
    from http.server import ThreadingHTTPServer
    from senti.web import make_handler
    from test_web import request as http

    monkeypatch.setattr("senti.web.unavailable_reason", lambda config, scheduled=True: None)
    monkeypatch.setattr(wanted, "run_claude", lambda *a, **k: (None, 0.4, json.dumps(PLAN), None))
    monkeypatch.setattr(fixer, "start", lambda config: None)
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([cfg], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        json_headers = {"Content-Type": "application/json", "Host": f"127.0.0.1:{port}"}
        status, page = http(port, "GET", "/features", headers={"Host": f"127.0.0.1:{port}"})
        assert status == 200 and b"Feature requests" in page
        status, data = http(port, "POST", "/api/wanted", {"text": " "}, json_headers)
        assert status == 400
        status, data = http(port, "POST", "/api/wanted", {"text": "Export the findings as CSV", "tests": False}, json_headers)
        wanted_id = json.loads(data)["id"]
        assert status == 200
        for _ in range(50):  # planned in the background
            if request(cfg, wanted_id)["state"] == "planned":
                break
            threading.Event().wait(0.05)
        status, data = http(port, "GET", "/api/wanted", headers={"Host": f"127.0.0.1:{port}"})
        [shown] = json.loads(data)["requests"]
        assert shown["state"] == "planned" and shown["tests"] == 0 and len(shown["parts"]) == 2 and "attachment" not in shown
        status, data = http(port, "POST", f"/api/wanted/{wanted_id}/start", {"note": "Keep it short"}, json_headers)
        assert status == 200 and json.loads(data) == {"queued": 1}
        status, data = http(port, "POST", f"/api/wanted/{wanted_id}/remove", {}, json_headers)
        assert status == 409 and "queued" in json.loads(data)["error"]
        # Claude may post one through the API from this machine; it is planned, and built only after Start
        status, data = http(port, "POST", "/api/wanted", {"text": "Fix the flaky test", "asked_by": "someone"}, json_headers)
        assert status == 400
        status, data = http(port, "POST", "/api/wanted", {"text": "Fix the flaky test", "asked_by": "claude"}, json_headers)
        assert status == 200
        claude_id = json.loads(data)["id"]
        for _ in range(50):
            if request(cfg, claude_id)["state"] == "planned":
                break
            threading.Event().wait(0.05)
        shown = next(r for r in json.loads(http(port, "GET", "/api/wanted", headers={"Host": f"127.0.0.1:{port}"})[1])["requests"]
                     if r["id"] == claude_id)
        assert shown["asked_by"] == "claude" and all(p["fix_status"] is None for p in shown["parts"])
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_part_that_needs_a_file_senti_may_not_change_comes_with_a_script_for_the_person(cfg, trees, monkeypatch):
    source, worktree = trees
    wanted_id = planned(cfg, monkeypatch)

    def run(cmd, *args, **kwargs):  # Claude changes nothing it may change, and writes the script for the rest
        assert "by-hand.sh" in cmd[2] and f"Write(/{worktree.resolve()}/{fixer.BY_HAND})" in cmd
        (worktree / fixer.BY_HAND).write_text("# Add SonarCloud's settings\nprintf 'sonar.sources=.\\n' > .sonarcloud.properties\n"
                                              "# Remove the file SonarCloud does not read\ngit rm -q sonar-project.properties\n")
        return None, 0.5, ("Built: SonarCloud reads its settings.\nBy hand: .sonarcloud.properties sonar-project.properties\n"
                           "Tests: passed: nothing to test.\nCommit: Give SonarCloud the settings file it reads"), None
    monkeypatch.setattr(wanted, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    (source / "sonar-project.properties").write_text("old\n")
    git(source, "add", "sonar-project.properties")
    git(source, "commit", "-qm", "SonarCloud settings")
    wanted.go(cfg, wanted_id)
    _, part_id = fixer._next_item(cfg)
    assert wanted.build(cfg, part_id) == "staged"
    assert not (worktree / fixer.BY_HAND).exists()  # taken out of the worktree
    part = request(cfg, wanted_id)["parts"][0]
    assert part["fix_files"] == [".sonarcloud.properties", "sonar-project.properties"]
    script = part["fix_by_hand"]
    assert script.startswith("#!/usr/bin/env bash\n# Written by Claude for Senti: part 1 of feature request")
    assert f"cd '{source}'" in script and "for path in '.sonarcloud.properties' 'sonar-project.properties'; do" in script
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == ""  # Senti ran nothing
    import subprocess
    subprocess.run(["bash", part["by_hand_path"]], check=True)  # the person runs it
    assert wanted.commit(cfg, part_id)["fix_status"] == "committed"
    assert fixer.git(str(source), "show", "--name-only", "--format=", "HEAD").splitlines() == [
        ".sonarcloud.properties", "sonar-project.properties"]
