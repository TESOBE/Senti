import json

import pytest

from senti import fixer, wanted
from senti.store import Store
from senti.web import instance_page
from test_fixer import cfg, new_finding, trees  # noqa: F401 (fixtures)
from test_history import git

BUILT = "Built: it exports.\nTests: passed: ExportTest, 3 tests.\nCommit: Export the findings as CSV"


def builder(worktree, monkeypatch, answer=BUILT, prompts=None):
    """Claude, building the request: it writes A.scala."""
    def run(cmd, *args, **kwargs):
        if prompts is not None:
            prompts.append(cmd[2])
        (worktree / "obp-api/src/A.scala").write_text("built\n")
        return None, 0.5, answer, None
    monkeypatch.setattr(wanted, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)


def request(cfg, wanted_id):
    return next(r for r in wanted.requests(cfg) if r["id"] == wanted_id)


def comment(cfg, wanted_id, text):
    store = Store(cfg.db_path)
    try:
        store.add_feedback(wanted_id, "comment", text, 7)
        store.commit()
    finally:
        store.close()


def test_a_request_is_built_as_one_change_staged_and_committed(cfg, trees, monkeypatch):
    source, worktree = trees
    prompts = []
    builder(worktree, monkeypatch, prompts=prompts)
    wanted_id = wanted.add(cfg, "Export the findings as CSV")
    assert request(cfg, wanted_id)["state"] == "new" and fixer._next_item(cfg) is None  # nothing until Fix this
    comment(cfg, wanted_id, "Leave out dismissed findings")
    assert wanted.build_it(cfg, wanted_id) == {"fix_status": "queued", "already": False}
    assert wanted.build_it(cfg, wanted_id) == {"fix_status": "queued", "already": True}  # pressed again
    assert fixer._next_item(cfg) == ("feature", wanted_id)
    assert wanted.build(cfg, wanted_id) == "staged"
    assert "Export the findings as CSV" in prompts[0] and "Leave out dismissed findings" in prompts[0]
    assert "part" not in prompts[0].lower().replace("partly", "")
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == "obp-api/src/A.scala"
    assert request(cfg, wanted_id)["state"] == "waiting"
    assert fixer.waiting(cfg).startswith(f"feature request #{wanted_id} is staged")
    assert wanted.commit(cfg, wanted_id)["fix_status"] == "committed"
    assert fixer.git(str(source), "log", "-1", "--format=%s") == "Export the findings as CSV"
    assert request(cfg, wanted_id)["state"] == "done"
    with pytest.raises(ValueError, match="new feature request"):
        wanted.build_it(cfg, wanted_id)  # more is a new request


def test_a_request_committed_with_git_is_done(cfg, trees, monkeypatch):
    source, worktree = trees
    builder(worktree, monkeypatch)
    wanted_id = wanted.add(cfg, "Export the findings as CSV")
    wanted.build_it(cfg, wanted_id)
    wanted.build(cfg, wanted_id)
    git(source, "commit", "-qm", "The export")  # committed in the IDE, not on the page
    assert fixer.waiting(cfg) is None
    shown = request(cfg, wanted_id)
    assert shown["state"] == "done" and shown["fix"].endswith("The export")


def test_a_finding_queued_for_fix_this_goes_before_a_feature_request(cfg, trees, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    wanted_id = wanted.add(cfg, "Export the findings as CSV")
    wanted.build_it(cfg, wanted_id)
    finding_id = new_finding(cfg)
    fixer.queue(cfg, finding_id)
    assert fixer._next_item(cfg) == ("finding", finding_id)
    wanted.to_front(cfg, wanted_id)  # moved to the front later than the finding: it goes first
    assert fixer._next_item(cfg) == ("feature", wanted_id)


def test_a_discarded_request_is_tried_again_with_what_happened_before(cfg, trees, monkeypatch):
    source, worktree = trees
    prompts = []
    builder(worktree, monkeypatch, prompts=prompts)
    wanted_id = wanted.add(cfg, "Export the findings as CSV")
    wanted.build_it(cfg, wanted_id)
    wanted.build(cfg, wanted_id)
    assert wanted.take_back(cfg, wanted_id) == {"fix_status": "discarded"}
    assert fixer.git(str(source), "status", "--porcelain") == ""
    assert request(cfg, wanted_id)["state"] == "tried" and wanted.next_request(cfg) is None
    comment(cfg, wanted_id, "Use a semicolon, not a comma")
    wanted.build_it(cfg, wanted_id)
    wanted.build(cfg, wanted_id)
    assert "What happened when it was tried before:\nBuilt: it exports." in prompts[1]
    assert "Use a semicolon, not a comma" in prompts[1]


def test_a_request_whose_tests_did_not_pass_is_not_staged(cfg, trees, monkeypatch):
    source, worktree = trees
    builder(worktree, monkeypatch, "Built: it exports.\nTests: did not pass: ExportTest failed.\nCommit: Export")
    wanted_id = wanted.add(cfg, "Export the findings as CSV")
    wanted.build_it(cfg, wanted_id)
    assert wanted.build(cfg, wanted_id) == "failed"
    assert fixer.git(str(source), "status", "--porcelain") == ""
    assert request(cfg, wanted_id)["state"] == "tried"


def test_the_builder_is_told_what_the_requests_and_findings_it_names_are(cfg, trees, monkeypatch):
    source, worktree = trees
    prompts = []
    builder(worktree, monkeypatch, prompts=prompts)
    first = wanted.add(cfg, "Export the findings as CSV")
    finding_id = new_finding(cfg)
    second = wanted.add(cfg, f"Add a button for the export in #{first}, and mind #{finding_id}")
    wanted.build_it(cfg, second)
    wanted.build(cfg, second)
    assert f"#{first}, a feature request (not built yet): Export the findings as CSV" in prompts[0]
    assert f"#{finding_id}, a finding: " in prompts[0]


def test_remove_from_queue_and_delete(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    wanted_id = wanted.add(cfg, "Export the findings as CSV")
    wanted.build_it(cfg, wanted_id)
    with pytest.raises(ValueError, match="Remove from queue"):
        wanted.remove(cfg, wanted_id)
    assert wanted.unqueue(cfg, wanted_id) == {"removed": wanted_id}
    assert request(cfg, wanted_id)["state"] == "new" and wanted.next_request(cfg) is None
    with pytest.raises(ValueError, match="waiting in the queue"):
        wanted.unqueue(cfg, wanted_id)
    assert wanted.remove(cfg, wanted_id) == {"removed": wanted_id}
    assert all(r["id"] != wanted_id for r in wanted.requests(cfg))


def test_a_database_with_feature_request_parts_loses_them(tmp_path):
    """A request planned in parts becomes one request: one built in part is not built, and knows what was committed;
    one with a part staged keeps that change; the person's notes become their comments."""
    path = str(tmp_path / "old.db")
    store = Store(path)  # today's tables, then the old ones in place of wanted's
    for number, text in ((1, "Export the findings"), (2, "Add a button"), (3, "Planned only")):
        store.add_item_finding("feature", number, text)
    store.db.execute("DROP TABLE wanted_steps")
    store.db.execute("DROP TABLE wanted")
    store.db.executescript("""
        CREATE TABLE wanted (id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, text TEXT NOT NULL, attachment_name TEXT,
            attachment TEXT, notes TEXT NOT NULL DEFAULT '[]', tests INTEGER NOT NULL DEFAULT 1, plan_status TEXT,
            plan_pid INTEGER, plan TEXT, questions TEXT NOT NULL DEFAULT '[]', plan_error TEXT, planned_at INTEGER,
            goal_id INTEGER, asked_by TEXT);
        CREATE TABLE wanted_parts (id INTEGER PRIMARY KEY, wanted_id INTEGER NOT NULL, position INTEGER NOT NULL,
            title TEXT NOT NULL, summary TEXT, detail TEXT NOT NULL, comment TEXT, fix_status TEXT, fix TEXT,
            fix_at INTEGER, fix_message TEXT, fix_files TEXT, fix_patch TEXT, fix_by_hand TEXT, fix_front INTEGER);
        CREATE TABLE wanted_steps (id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL, ts INTEGER NOT NULL,
            kind TEXT NOT NULL, text TEXT NOT NULL);
        INSERT INTO wanted (id, ts, text, notes, plan_status, plan) VALUES
            (1, 100, 'Export the findings', '["Leave out dismissed ones"]', 'planned', 'In two parts'),
            (2, 100, 'Add a button', '[]', 'planned', 'One part'),
            (3, 100, 'Planned only', '[]', 'planned', 'Three parts');
        INSERT INTO wanted_parts (wanted_id, position, title, detail, comment, fix_status, fix, fix_at) VALUES
            (1, 1, 'The function', 'd', NULL, 'committed', 'abc on main: Add the export function', 5),
            (1, 2, 'The button', 'd', 'Make it blue', 'discarded', 'Built: a button.', 6),
            (2, 1, 'The button', 'd', NULL, 'staged', 'Built: a button.', 7),
            (3, 1, 'One', 'd', NULL, NULL, NULL, NULL);
        INSERT INTO wanted_steps (part_id, ts, kind, text) VALUES (1, 5, 'tool', 'Edit');
    """)
    store.db.execute("UPDATE wanted_parts SET fix_files = '[\"A.scala\"]', fix_message = 'Add a button', "
                     "fix_patch = 'diff' WHERE wanted_id = 2")
    store.commit()
    store.close()
    store = Store(path)
    try:
        tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        columns = {r[1] for r in store.db.execute("PRAGMA table_info(wanted)")}
        rows = {r["id"]: dict(r) for r in store.db.execute("SELECT * FROM wanted")}
        comments = fixer.comments_of(store, 1)
        step_columns = {r[1] for r in store.db.execute("PRAGMA table_info(wanted_steps)")}
    finally:
        store.close()
    assert "wanted_parts" not in tables and not columns & {"plan", "plan_status", "questions", "notes"}
    assert "wanted_id" in step_columns
    assert rows[1]["fix_status"] is None and rows[1]["fix"] == "Committed before: abc on main: Add the export function"
    assert (rows[2]["fix_status"], rows[2]["fix_files"], rows[2]["fix_patch"]) == ("staged", '["A.scala"]', "diff")
    assert rows[3]["fix_status"] is None and rows[3]["fix"] is None
    assert comments == ["Leave out dismissed ones", "Make it blue"]
    assert (tmp_path / "old.db.before-one-change.bak").exists()


def test_the_page_adds_a_request_and_fix_this_builds_it(cfg, trees, monkeypatch):
    import threading
    from http.server import ThreadingHTTPServer
    from senti.web import make_handler
    from test_web import request as http

    monkeypatch.setattr("senti.web.unavailable_reason", lambda config, scheduled=True: None)
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([cfg], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        json_headers = {"Content-Type": "application/json", "Host": f"127.0.0.1:{port}"}
        status, page = http(port, "GET", instance_page(cfg, "features"), headers={"Host": f"127.0.0.1:{port}"})
        assert status == 200 and b"Feature requests" in page
        status, data = http(port, "POST", "/api/wanted", {"text": " "}, json_headers)
        assert status == 400
        status, data = http(port, "POST", "/api/wanted", {"text": "Export the findings as CSV", "tests": False}, json_headers)
        assert status == 200
        wanted_id = json.loads(data)["id"]
        status, data = http(port, "GET", "/api/wanted", headers={"Host": f"127.0.0.1:{port}"})
        [shown] = json.loads(data)["requests"]
        assert shown["state"] == "new" and shown["tests"] == 0 and "attachment" not in shown and "fix_patch" not in shown
        answering = []
        monkeypatch.setattr("senti.replies.start", lambda config, number: answering.append(number) or {"reply_status": "running"})
        monkeypatch.setattr("senti.web.unavailable_reason", lambda config, scheduled=True: None)
        status, data = http(port, "POST", f"/api/findings/{wanted_id}/feedback", {"verdict": "comment", "comment": "Keep it short"}, json_headers)
        assert status == 200 and json.loads(data)["reply_status"] == "running" and answering == [wanted_id]  # answered, and kept for the build
        status, data = http(port, "POST", f"/api/wanted/{wanted_id}/text", {"text": "Export the findings as CSV, sorted"}, json_headers)
        assert status == 200 and request(cfg, wanted_id)["text"] == "Export the findings as CSV, sorted"  # Edit
        status, data = http(port, "POST", f"/api/wanted/{wanted_id}/text", {"text": ""}, json_headers)
        assert status == 409
        status, data = http(port, "POST", f"/api/findings/{wanted_id}/fix", {"tests": False}, json_headers)
        assert status == 200 and json.loads(data)["fix_status"] == "queued"
        status, data = http(port, "POST", f"/api/findings/{wanted_id}/feedback", {"verdict": "dismissed"}, json_headers)
        assert status == 409 and "Remove from queue" in json.loads(data)["error"]
        # Claude may post one through the API from this machine; it is built only after Fix this
        status, data = http(port, "POST", "/api/wanted", {"text": "Fix the flaky test", "asked_by": "someone"}, json_headers)
        assert status == 400
        status, data = http(port, "POST", "/api/wanted", {"text": "Fix the flaky test", "asked_by": "claude"}, json_headers)
        assert status == 200
        claude_id = json.loads(data)["id"]
        shown = request(cfg, claude_id)
        assert shown["asked_by"] == "claude" and shown["state"] == "new"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_request_that_needs_a_file_senti_never_changes_comes_with_a_script_for_the_person(cfg, trees, monkeypatch):
    source, worktree = trees

    def run(cmd, *args, **kwargs):  # Claude changes nothing it may change, and writes the script for the rest
        assert "by-hand.sh" in cmd[2] and f"Edit(/{worktree.resolve()}/{fixer.BY_HAND})" in cmd
        (worktree / fixer.BY_HAND).write_text("# Add the new workflow\nprintf 'name: build\\n' > .github/workflows/build.yml\n"
                                              "# Remove the old one\ngit rm -q .github/workflows/old.yml\n")
        return None, 0.5, ("Built: the build runs in CI.\nBy hand: .github/workflows/build.yml .github/workflows/old.yml\n"
                           "Tests: passed: nothing to test.\nCommit: Give SonarCloud the settings file it reads"), None
    monkeypatch.setattr(wanted, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    (source / ".github/workflows").mkdir(parents=True)
    (source / ".github/workflows/old.yml").write_text("old\n")
    git(source, "add", ".github/workflows/old.yml")
    git(source, "commit", "-qm", "The old workflow")
    wanted_id = wanted.add(cfg, "Give SonarCloud the settings file it reads")
    wanted.build_it(cfg, wanted_id)
    assert wanted.build(cfg, wanted_id) == "staged"
    assert not (worktree / fixer.BY_HAND).exists()  # taken out of the worktree
    shown = request(cfg, wanted_id)
    assert shown["fix_files"] == [".github/workflows/build.yml", ".github/workflows/old.yml"]
    script = shown["fix_by_hand"]
    assert script.startswith(f"#!/usr/bin/env bash\n# Written by Claude for Senti: feature request #{wanted_id}")
    assert f"cd '{source}'" in script and "for path in '.github/workflows/build.yml' '.github/workflows/old.yml'; do" in script
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == ""  # Senti ran nothing
    import subprocess
    subprocess.run(["bash", shown["by_hand_path"]], check=True)  # the person runs it
    assert wanted.commit(cfg, wanted_id)["fix_status"] == "committed"
    assert fixer.git(str(source), "show", "--name-only", "--format=", "HEAD").splitlines() == [
        ".github/workflows/build.yml", ".github/workflows/old.yml"]


def test_a_request_that_needs_a_file_senti_may_be_allowed_to_change_stops_and_says_which(cfg, trees, monkeypatch):
    source, worktree = trees

    def run(cmd, *args, **kwargs):
        (worktree / fixer.BY_HAND).write_text("# Add the release note\nprintf 'note\\n' >> release_notes.md\n")
        return None, 0.5, ("Built: the endpoint and its release note.\nBy hand: release_notes.md\n"
                           "Tests: passed: nothing to test.\nCommit: Add the endpoint"), None
    monkeypatch.setattr(wanted, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    wanted_id = wanted.add(cfg, "Add the endpoint, with a release note")
    wanted.build_it(cfg, wanted_id)
    assert wanted.build(cfg, wanted_id) == "failed"
    shown = request(cfg, wanted_id)
    assert shown["fix"].startswith("Needs access: release_notes.md\n") and not shown["fix_by_hand"]
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == ""


def test_the_person_can_edit_a_request_until_it_is_being_built(cfg, trees, monkeypatch):
    source, worktree = trees
    prompts = []
    builder(worktree, monkeypatch, prompts=prompts)
    wanted_id = wanted.add(cfg, "Export the findings")
    assert wanted.edit(cfg, wanted_id, "  Export the findings as CSV\nWith a header line  ") == {"edited": wanted_id}
    store = Store(cfg.db_path)
    try:
        title = store.db.execute("SELECT title FROM findings WHERE id = ?", (wanted_id,)).fetchone()["title"]
    finally:
        store.close()
    assert title == "Export the findings as CSV"  # its row on the page shows the new wording
    with pytest.raises(ValueError, match="Say what"):
        wanted.edit(cfg, wanted_id, " ")
    wanted.build_it(cfg, wanted_id)
    wanted.edit(cfg, wanted_id, "Export the findings as CSV, with a header line")  # queued: the build reads this
    wanted.build(cfg, wanted_id)
    assert "What they want:\nExport the findings as CSV, with a header line\n" in prompts[0]
    with pytest.raises(ValueError, match="To commit"):
        wanted.edit(cfg, wanted_id, "Something else")  # staged: built from the old wording


def test_the_guards_against_future_bugs_senti_suggests_are_flagged_so_the_pages_can_hide_them(cfg):
    from senti import resilience
    guard_id = wanted.add(cfg, resilience.class_request("Path not checked", 4))
    probe_id = wanted.add(cfg, resilience.guard_text("Use the shared helper", "did it by hand", ["A.scala"]))
    own_id = wanted.add(cfg, "Add a guard page for the admins")
    flagged = {r["id"]: r["guard"] for r in wanted.requests(cfg)}
    assert flagged == {guard_id: True, probe_id: True, own_id: False}
