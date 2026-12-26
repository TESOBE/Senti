import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from senti import commits
from senti.web import make_handler


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path):
    """A checkout with one commit, then: a changed file, a deleted one, two new ones and a .env."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test Person")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("print('one')\n")
    (repo / "old.py").write_text("gone\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "First")
    (repo / "app.py").write_text("print('two')\n")
    (repo / "old.py").unlink()
    (repo / "token.py").write_text("def token(): pass\n")
    (repo / "test_token.py").write_text("def test_token(): pass\n")
    (repo / ".env").write_text("SECRET=do-not-send\n")
    return repo


@pytest.fixture
def checkout(config, repo):
    c = replace(config, obp_api_source=str(repo))
    return commits.checkout_of([c], c.service)


def test_changes_lists_every_kind_of_change_and_marks_secrets(checkout):
    listed = {c["path"]: c for c in commits.changes(checkout.source)}
    assert set(listed) == {"app.py", "old.py", "token.py", "test_token.py", ".env"}
    assert listed["app.py"]["state"] == "changed" and listed["old.py"]["state"] == "deleted"
    assert listed["token.py"]["state"] == "new" and not listed["token.py"]["staged"]
    assert listed[".env"]["secret"] and not listed["token.py"]["secret"]


def test_a_service_was_last_worked_on_now_with_changes_in_its_folder_else_at_its_last_commit_there(repo):
    (repo / "apps" / "portal").mkdir(parents=True)
    (repo / "apps" / "portal" / "page.ts").write_text("one\n")
    (repo / "apps" / "manager").mkdir(parents=True)
    (repo / "apps" / "manager" / "page.ts").write_text("one\n")
    git(repo, "add", "apps")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "Apps"], check=True, capture_output=True,
                   env={**os.environ, "GIT_COMMITTER_DATE": "@1000000000 +0000"})
    (repo / "apps" / "manager" / "page.ts").write_text("two\n")
    before = int(time.time())
    found = commits.worked_on(str(repo), {"portal": "apps/portal", "manager": "apps/manager/", "all": ""},
                              commits.changes(str(repo)))
    assert found["portal"] == 1000000000  # its last commit
    assert found["manager"] >= before and found["all"] >= before  # changed now


def test_what_is_a_secret():
    assert commits.is_secret(".env") and commits.is_secret("apps/portal/.env.local") and commits.is_secret("keys/server.pem")
    assert not commits.is_secret(".env.example") and not commits.is_secret("src/env.ts")


def test_stage_replaces_what_was_staged_and_refuses_secrets_and_unknown_paths(checkout, repo):
    git(repo, "add", "app.py")
    assert commits.stage(checkout, ["token.py", "test_token.py"])["staged"] == ["test_token.py", "token.py"]
    with pytest.raises(ValueError, match="secrets"):
        commits.stage(checkout, [".env"])
    with pytest.raises(ValueError, match="not changed"):
        commits.stage(checkout, ["../elsewhere.py"])
    assert commits.staged_paths(checkout.source) == {"test_token.py", "token.py"}  # a refusal leaves it as it was


def test_a_group_commits_only_when_exactly_its_files_are_staged_and_the_others_stay(checkout, repo):
    commits.save_groups(checkout.source, [
        {"id": "g1", "subject": "Add tokens", "body": "", "files": ["token.py", "test_token.py"]},
        {"id": "g2", "subject": "Say two", "body": "", "files": ["app.py", "old.py"]},
    ])
    with pytest.raises(ValueError, match="Nothing is staged"):
        commits.commit(checkout, "g2", "Say two", "")
    commits.stage(checkout, ["token.py"])
    with pytest.raises(ValueError, match="not staged: test_token.py"):
        commits.commit(checkout, "g1", "Add tokens", "")
    # Groups can be committed in any order: the second first
    commits.stage(checkout, ["app.py", "old.py"])
    body = "The app said one.\nIt now says two, as asked.\n\nOld is gone."
    done = commits.commit(checkout, "g2", "Say two", body)
    assert done["subject"] == "Say two"
    assert git(repo, "log", "-1", "--format=%B") == "Say two\n\nThe app said one. It now says two, as asked.\n\nOld is gone.\n\n"
    state = commits.state(checkout)
    assert [g["id"] for g in state["groups"]] == ["g1"] and state["groups"][0]["files"] == ["token.py", "test_token.py"]
    assert state["not_grouped"] == [".env"]


def test_the_state_leaves_out_files_committed_outside_senti(checkout, repo):
    commits.save_groups(checkout.source, [{"id": "g1", "subject": "Add tokens", "body": "", "files": ["token.py", "test_token.py"]}])
    git(repo, "add", "token.py")
    git(repo, "commit", "-q", "-m", "Token, from the IDE")
    state = commits.state(checkout)
    assert state["groups"][0]["files"] == ["test_token.py"] and not state["groups"][0]["staged"]
    assert state["head"]["subject"] == "Token, from the IDE"


def test_a_file_is_in_one_group_only():
    groups = commits.save_groups("/nowhere", [{"id": "a", "subject": "A", "files": ["x", "y"]},
                                              {"id": "a", "subject": "B", "files": ["y", "z"]}])
    assert [g["id"] for g in groups] == ["a", "ax"] and groups[1]["files"] == ["z"]


def test_claudes_groups_hold_only_changed_files_and_nothing_is_left_out(checkout):
    listed = commits.changes(checkout.source)
    answer = "Here they are:\n" + json.dumps({"groups": [
        {"subject": "Add tokens.", "body": "Tokens.", "files": ["token.py", "test_token.py", "../../etc/passwd"]},
        {"subject": "Say two", "body": "", "files": ["app.py", "token.py"]},
    ]})
    groups = commits.parse_groups(answer, listed)
    assert [g["files"] for g in groups] == [["token.py", "test_token.py"], ["app.py"], ["old.py", ".env"]]
    assert groups[2]["subject"] == ""
    with pytest.raises(ValueError):
        commits.parse_groups("I could not do it", listed)


def test_grouping_sends_the_changes_on_stdin_without_secrets_and_keeps_the_groups(checkout, monkeypatch):
    sent = {}

    def fake_claude(cmd, env, timeout, on_step, stopped, stdin_text=None, result_max=2000):
        sent["cmd"], sent["prompt"] = cmd, stdin_text
        return None, 0.12, json.dumps({"groups": [{"subject": "Add tokens", "body": "Why.", "files": ["token.py"]}]}), "model"

    monkeypatch.setattr(commits, "run_claude", fake_claude)
    assert commits.suggest(checkout) == {"started": True}
    for _ in range(100):
        if not commits.state(checkout)["suggesting"]:
            break
        time.sleep(0.05)
    state = commits.state(checkout)
    assert state["suggest_error"] is None and state["cost_usd"] == 0.12
    assert state["groups"][0]["subject"] == "Add tokens" and len(state["groups"]) == 2  # the rest in a last group
    assert "print('two')" in sent["prompt"] and "def token(): pass" in sent["prompt"]
    assert "do-not-send" not in sent["prompt"] and ".env (new, holds secrets)" in sent["prompt"]
    assert "-p" in sent["cmd"] and not any("print(" in part for part in sent["cmd"])  # the prompt is not an argument


@pytest.fixture
def server(config, repo):
    c = replace(config, obp_api_source=str(repo))
    allowed = set()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([c], allowed))
    port = httpd.server_address[1]
    allowed.add(f"127.0.0.1:{port}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield port, c.service
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, headers=None):
    conn = HTTPConnection("127.0.0.1", port)
    conn.request(method, path, body=json.dumps(body) if body is not None else None,
                 headers={"Content-Type": "application/json", **(headers or {})})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, data


def test_the_changes_page_stages_and_commits_a_group(server, repo):
    port, service = server
    status, page = call(port, "GET", "/changes")
    assert status == 200 and b"<title>Senti Changes</title>" in page
    status, data = call(port, "GET", "/api/commits")
    listed = json.loads(data)[0]
    assert status == 200 and listed["changed"] == 5 and listed["worked_on"][service] >= time.time() - 60  # changed now
    q = f"?service={service}"
    status, _ = call(port, "POST", "/api/commits/groups" + q, {"groups": [{"id": "g1", "subject": "Add tokens", "body": "", "files": ["token.py"]}]})
    assert status == 200
    status, data = call(port, "POST", "/api/commits/stage" + q, {"files": [".env"]})
    assert status == 409 and "secrets" in json.loads(data)["error"]
    assert call(port, "POST", "/api/commits/stage" + q, {"files": ["token.py"]})[0] == 200
    status, data = call(port, "POST", "/api/commits/commit" + q, {"id": "g1", "subject": "Add tokens", "body": "So there are tokens."})
    assert status == 200 and git(repo, "log", "-1", "--format=%s").strip() == "Add tokens"
    status, data = call(port, "GET", "/api/commits/state" + q)
    assert status == 200 and json.loads(data)["groups"] == []
    assert call(port, "GET", "/api/commits/state?service=nothing")[0] == 404


def test_the_commit_page_refuses_another_origin(server):
    port, service = server
    status, _ = call(port, "POST", f"/api/commits/stage?service={service}", {"files": ["token.py"]},
                     headers={"Origin": "http://evil.example"})
    assert status == 403


def test_a_files_changes_are_shown_but_not_a_secrets_or_an_unchanged_files(checkout, repo):
    changed = commits.file_diff(checkout.source, "app.py")
    assert changed["state"] == "changed" and "-print('one')" in changed["diff"] and "+print('two')" in changed["diff"]
    new = commits.file_diff(checkout.source, "token.py")
    assert new["state"] == "new" and new["diff"] == "@@ new file, 1 lines @@\n+def token(): pass"
    assert "-gone" in commits.file_diff(checkout.source, "old.py")["diff"]
    secret = commits.file_diff(checkout.source, ".env")
    assert secret["diff"] is None and "secrets" in secret["note"]
    (repo / "picture.bin").write_bytes(b"\0\1\2")
    assert commits.file_diff(checkout.source, "picture.bin")["note"] == "A binary file, not shown."
    with pytest.raises(ValueError, match="not changed"):
        commits.file_diff(checkout.source, "../../etc/passwd")


def test_explain_the_diff_shows_more_context_and_sends_claude_only_that_files_changes(checkout, repo, monkeypatch):
    lines = [f"line {n}" for n in range(1, 41)]
    (repo / "long.py").write_text("\n".join(lines) + "\n")
    git(repo, "add", "long.py")
    git(repo, "commit", "-q", "-m", "Long")
    (repo / "long.py").write_text("\n".join(lines[:20] + ["changed"] + lines[21:]) + "\n")
    assert "line 10\n" not in commits.file_diff(checkout.source, "long.py")["diff"]  # 3 lines around the change
    assert " line 1\n" in commits.file_diff(checkout.source, "long.py", commits.EXPLAIN_CONTEXT_LINES)["diff"]
    asked = []
    monkeypatch.setattr(commits, "ask", lambda config, text, budget, timeout_minutes: (asked.append(text), (None, " Line 21 now says changed. "))[1])
    assert commits.explain(checkout, "long.py") == {"path": "long.py", "explanation": "Line 21 now says changed."}
    assert "+changed" in asked[0] and " line 1\n" in asked[0] and "app.py" not in asked[0]
    with pytest.raises(ValueError, match="secrets"):
        commits.explain(checkout, ".env")
    assert len(asked) == 1  # a secret is never sent
    earlier = [{"question": "Why line 21?", "answer": "It was the old label."}]
    commits.explain(checkout, "long.py", "Is anything else using it?", earlier)
    assert "Why line 21?" in asked[1] and "It was the old label." in asked[1] and "Is anything else using it?" in asked[1]
    assert "+changed" in asked[1]  # the diff goes with every question
    with pytest.raises(ValueError, match="Write your question"):
        commits.explain(checkout, "long.py", "  ")
    with pytest.raises(ValueError, match="Earlier questions"):
        commits.explain(checkout, "long.py", "And?", [{"question": "no answer"}])


def test_the_commit_page_shows_a_files_changes(server):
    port, service = server
    status, data = call(port, "GET", f"/api/commits/diff?service={service}&path=app.py")
    assert status == 200 and "+print('two')" in json.loads(data)["diff"]
    status, data = call(port, "GET", f"/api/commits/diff?service={service}&path=.env")
    assert status == 200 and "do-not-send" not in data.decode()
    assert call(port, "GET", f"/api/commits/diff?service={service}&path=nothing.py")[0] == 404
    assert call(port, "GET", f"/api/commits/diff?service={service}")[0] == 404


def test_resting_on_a_file_name_shows_a_quick_look_at_its_changes(server):
    port, service = server
    page = call(port, "GET", "/changes")[1].decode()
    assert '<script src="/peek.js"></script>' in page and "Peek.attach(b, { service, path," in page
    assert "if (Peek.isOpen()) Peek.hide();" in page  # Escape closes it first
    status, script = call(port, "GET", "/peek.js")
    script = script.decode()
    assert status == 200
    for listens in ("'mouseenter', (e) => soon(target, e.clientX)", "'focus', () => soon(target, null)",
                    "'mouseleave', (e) => left(target, e)",  # leaving the name does not close it
                    "if (e.clientX < leftAt - BACK_PX) hide();"):  # going back left does
        assert listens in script
    assert "hide(); }, { passive: true, capture: true }" not in script  # scrolling the page does not close it
    assert "const LINES_MOST = 2000;" in script and "more line" in script  # all of a diff, to scroll
    assert "peek.style.width = `${innerWidth - left - 8}px`" in script and "height: calc(100vh - 16px)" in script
    assert "fetched[key] ||= fetch(`/api/commits/diff?service=" in script  # kept once fetched, with 3 lines of context
    status, data = call(port, "GET", f"/api/commits/diff?service={service}&path=app.py")
    assert status == 200 and "+print('two')" in json.loads(data)["diff"]


def test_the_quick_look_says_it_does_not_wait_for_what_it_opens(server):
    port, _ = server
    script = call(port, "GET", "/peek.js")[1].decode()
    # the timer starts show without waiting, and says so with void
    assert "mouseX = x; void show(target); }, DELAY_MS)" in script
    assert "mouseX = x; show(target);" not in script


def test_a_findings_related_files_have_the_same_quick_look(server):
    port, _ = server
    page = call(port, "GET", "/grid")[1].decode()  # the same file as an instance's findings page
    assert '<script src="/peek.js"></script>' in page
    assert "peekable(el('a', { href: changesHref(fileOf(named))" in page  # Related files
    assert "peekable(el('a', { href: changesHref(p.path)" in page  # the lines it names
    assert "'It has no uncommitted changes in the checkout.'" in page
    assert "`back=${encodeURIComponent(findingHref(open.id))}" in page  # the Changes page links back to the finding
    changes = call(port, "GET", "/changes")[1].decode()
    assert '<a href="/" id="back" hidden>' in changes and "only one of an instance's pages on Senti itself" in changes



def test_the_page_gets_the_editor_link_zed_unless_one_is_set(config, checkout, monkeypatch):
    assert config.editor_url == "zed://file{path}" and commits.state(checkout)["editor_url"] == "zed://file{path}"
    monkeypatch.setenv("SENTINEL_EDITOR_URL", "vscode://file{path}")
    assert type(config).from_env().editor_url == "vscode://file{path}"


def test_a_folder_git_will_not_work_in_says_why(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert commits.git_problem(str(plain)) == f"{plain} is not a git checkout"
    assert commits.git_problem(str(tmp_path / "missing")).endswith("is not a folder")

    class Refused:
        returncode, stdout = 128, ""
        stderr = "fatal: detected dubious ownership in repository at '/x'"

    monkeypatch.setattr(commits, "run_git", lambda *args, **kwargs: Refused())
    said = commits.git_problem(str(tmp_path))
    assert "another user" in said and f"git config --global --add safe.directory {tmp_path}" in said


@pytest.fixture
def remote_pair(tmp_path, config):
    """A bare remote, the person's checkout of it on main, and another clone that pushes to it as well."""
    remote, mine, other = tmp_path / "remote.git", tmp_path / "mine", tmp_path / "other"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    for clone in (mine, other):
        git(tmp_path, "clone", "-q", str(remote), str(clone))
        git(clone, "config", "user.name", "Test Person")
        git(clone, "config", "user.email", "test@example.com")
        git(clone, "checkout", "-q", "-b", "main")
    (mine / "a.txt").write_text("one\n")
    git(mine, "add", "-A")
    git(mine, "commit", "-q", "-m", "First")
    c = replace(config, obp_api_source=str(mine))
    return commits.checkout_of([c], c.service), mine, other


def commit_file(repo, name, text):
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"Change {name}")


def test_push_sets_the_upstream_of_a_new_branch_then_pushes_only_when_there_is_something(remote_pair):
    checkout, mine, other = remote_pair
    state = commits.remote_state(checkout.source)
    assert (state["branch"], state["upstream"], state["push_to"]) == ("main", None, "origin/main")
    assert "Pushed main to origin/main" in commits.sync(checkout, "push")["said"]
    state = commits.remote_state(checkout.source)
    assert (state["upstream"], state["ahead"], state["behind"]) == ("origin/main", 0, 0)
    assert "Nothing to push" in commits.sync(checkout, "push")["said"]


def test_fetch_counts_what_to_pull_and_a_rejected_push_says_to_pull_first(remote_pair):
    checkout, mine, other = remote_pair
    commits.sync(checkout, "push")
    git(other, "pull", "-q", "origin", "main")
    commit_file(other, "b.txt", "theirs\n")
    git(other, "push", "-q", "origin", "main")
    commit_file(mine, "c.txt", "mine\n")
    assert "1 commit to pull, 1 to push" in commits.sync(checkout, "fetch")["said"]
    with pytest.raises(ValueError, match="Pull \\(or Pull with rebase\\) first"):
        commits.sync(checkout, "push")
    assert "with rebase" in commits.sync(checkout, "pull-rebase")["said"]
    state = commits.remote_state(checkout.source)
    assert (state["ahead"], state["behind"]) == (1, 0)
    assert git(mine, "log", "--format=%s").split("\n")[:3] == ["Change c.txt", "Change b.txt", "First"]
    commits.sync(checkout, "push")
    assert "Already up to date" in commits.sync(checkout, "pull")["said"]


def test_a_conflicting_pull_says_how_to_go_on_and_the_buttons_wait_until_it_is_done(remote_pair):
    checkout, mine, other = remote_pair
    commits.sync(checkout, "push")
    git(other, "pull", "-q", "origin", "main")
    commit_file(other, "a.txt", "theirs\n")
    git(other, "push", "-q", "origin", "main")
    commit_file(mine, "a.txt", "mine\n")
    with pytest.raises(ValueError, match="stopped with conflicts.*git merge --abort"):
        commits.sync(checkout, "pull")
    assert commits.remote_state(checkout.source)["stopped_in"] == "merge"
    with pytest.raises(ValueError, match="middle of a merge"):
        commits.sync(checkout, "push")
    git(mine, "merge", "--abort")
    with pytest.raises(ValueError, match="stopped with conflicts.*git rebase --abort"):
        commits.sync(checkout, "pull-rebase")
    assert commits.remote_state(checkout.source)["stopped_in"] == "rebase"


def test_pull_needs_an_upstream_and_unknown_actions_are_refused(remote_pair):
    checkout, mine, other = remote_pair
    with pytest.raises(ValueError, match="no upstream"):
        commits.sync(checkout, "pull")
    with pytest.raises(ValueError, match="Not one of"):
        commits.sync(checkout, "push --force")


def test_the_changes_page_fetches_and_shows_the_remote(server):
    port, service = server
    status, data = call(port, "POST", f"/api/commits/fetch?service={service}", {})
    assert status == 200 and json.loads(data)["said"] == "Fetched."  # the test checkout has no remote: nothing to fetch
    status, data = call(port, "GET", f"/api/commits/state?service={service}")
    assert json.loads(data)["remote"]["branch"] == "main"


def write_hint(repo, name, text):
    folder = repo / "DO_NOT_COMMIT" / "hints_for_senti"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


def test_hints_are_read_newest_first_and_old_ones_are_ignored(repo):
    from datetime import date
    (repo / ".gitignore").write_text("DO_NOT_COMMIT/\n")
    write_hint(repo, "2026-11-23-aaaaaaaa.md", "Written: 2026-11-23\nSix days old, so kept\n")
    write_hint(repo, "2026-11-29-bbbbbbbb.md", "Written: 2026-11-29\nThe newest\n")
    write_hint(repo, "2026-11-10-cccccccc.md", "Written: 2026-11-10\nMore than a week old\n")
    write_hint(repo, "undated.md", "Written: 2026-11-25\nDated by its Written line\n")
    write_hint(repo, "notes.txt", "Not Markdown\n")
    found = commits.hints(str(repo), today=date(2026, 11, 29))
    assert [h["name"] for h in found] == ["2026-11-29-bbbbbbbb.md", "undated.md", "2026-11-23-aaaaaaaa.md"]
    assert "DO_NOT_COMMIT/hints_for_senti/2026-11-29-bbbbbbbb.md" not in [c["path"] for c in commits.changes(str(repo))]


def test_the_prompt_shows_hints_below_the_rules(repo):
    from datetime import date
    write_hint(repo, f"{date.today().isoformat()}-dddddddd.md", "Put app.py and token.py together\n")
    text = commits.prompt(str(repo), commits.changes(str(repo)))
    assert text.index(commits.RULES) < text.index("Put app.py and token.py together") < text.index("The changes:")
    assert "rank below the rules above" in text and "follow the newer one" in text


def test_no_hints_folder_adds_nothing_to_the_prompt(repo):
    assert commits.hints(str(repo)) == []
    assert "Hints from the sessions" not in commits.prompt(str(repo), commits.changes(str(repo)))


def test_discuss_with_agent_sends_all_of_the_groups_changes_and_checks_the_proposal(checkout, monkeypatch):
    commits.save_groups(checkout.source, [
        {"id": "g1", "subject": "Count to two", "body": "", "files": ["app.py", "old.py"]},
        {"id": "g2", "subject": "Add a token", "body": "", "files": ["token.py", "test_token.py"]}])
    asked = []
    answer = {"answer": "It prints two now.", "proposal": {"subject": "  Print  two ", "body": "Because.", "files": ["app.py", "token.py", "nowhere.py"]}}
    monkeypatch.setattr(commits, "ask", lambda config, text, budget, timeout_minutes: (asked.append(text), (None, json.dumps(answer)))[1])
    said = commits.discuss(checkout, "g1", "Put token.py in here and shorten the subject")
    # Every file of the group goes to Claude, the other groups are only named, and a file not changed is never proposed
    assert "+print('two')" in asked[0] and "=== old.py (deleted)" in asked[0] and "=== token.py" not in asked[0]
    assert "Group 2: Add a token: token.py, test_token.py" in asked[0] and "Put token.py in here" in asked[0]
    assert said == {"id": "g1", "answer": "It prints two now.", "proposal": {"subject": "Print two", "body": "Because.", "files": ["app.py", "token.py"]}}
    # What was said before goes with the next message; a plain answer, not JSON, is taken as it is, with no proposal
    monkeypatch.setattr(commits, "ask", lambda config, text, budget, timeout_minutes: (asked.append(text), (None, "Just words."))[1])
    earlier = [{"question": "Why two?", "answer": "The tests count to two."}]
    assert commits.discuss(checkout, "g1", "Fine", earlier)["proposal"] is None
    assert "Why two?" in asked[1] and "The tests count to two." in asked[1]
    with pytest.raises(ValueError, match="Write your question"):
        commits.discuss(checkout, "g1", " ")
    with pytest.raises(ValueError, match="not on the page"):
        commits.discuss(checkout, "g9", "Hello")
    assert len(asked) == 2


def staged_fix(config, files, said="Fixed: it checks the bank."):
    """A finding whose fix Senti has staged in the checkout, changing these files."""
    from senti.store import Store
    store = Store(config.db_path)
    try:
        fid = store.upsert_finding({"key": "k", "title": "t", "category": "security", "signature_ids": [], "evidence": "e",
                                    "hypothesis": "h", "files": [], "suggested_fix": "f", "impact": 1, "confidence": 0.5,
                                    "effort": 1, "trend": "new"})
        store.db.execute("UPDATE findings SET fix_status = 'staged', fix = ?, fix_files = ? WHERE id = ?",
                         (said, json.dumps(files), fid))
        store.commit()
        return fid
    finally:
        store.close()


def fix_of(config, fid):
    from senti.store import Store
    store = Store(config.db_path)
    try:
        return dict(store.db.execute("SELECT status, fix_status, fix FROM findings WHERE id = ?", (fid,)).fetchone())
    finally:
        store.close()


def test_revert_takes_a_groups_changes_out_and_a_stash_brings_them_back(checkout, repo, monkeypatch):
    monkeypatch.setattr(commits.fixer, "start", lambda config: None)
    git(repo, "add", "token.py")
    reverted = commits.revert(checkout, [checkout.config], ["app.py", "old.py", "token.py"], "Check the token")
    assert reverted["reverted"] == ["app.py", "old.py", "token.py"] and reverted["findings"] == []
    assert (repo / "app.py").read_text() == "print('one')\n" and (repo / "old.py").exists() and not (repo / "token.py").exists()
    assert {c["path"] for c in commits.changes(str(repo))} == {"test_token.py", ".env"}  # the others stay
    assert "Senti Revert: Check the token" in git(repo, "stash", "list")
    git(repo, "stash", "pop")
    assert (repo / "app.py").read_text() == "print('two')\n" and (repo / "token.py").exists()


def test_revert_refuses_secrets_and_files_that_are_not_changed(checkout):
    with pytest.raises(ValueError, match="secrets"):
        commits.revert(checkout, [checkout.config], [".env"])
    with pytest.raises(ValueError, match="not changed"):
        commits.revert(checkout, [checkout.config], ["nothing.py"])


def test_revert_puts_a_staged_fix_back_open_with_what_claude_reported(checkout, repo, monkeypatch):
    monkeypatch.setattr(commits.fixer, "start", lambda config: None)
    monkeypatch.setattr(commits.fixer, "stage_next_now", lambda config: None)
    fid = staged_fix(checkout.config, ["token.py", "test_token.py"])
    assert commits.revert(checkout, [checkout.config], ["token.py", "test_token.py"])["findings"] == [fid]
    after = fix_of(checkout.config, fid)
    assert after == {"status": "open", "fix_status": "discarded", "fix": "Fixed: it checks the bank."}


def test_revert_refuses_to_take_out_half_of_a_staged_fix(checkout, repo):
    fid = staged_fix(checkout.config, ["token.py", "test_token.py"])
    with pytest.raises(ValueError, match=f"#{fid}'s staged fix also changes test_token.py"):
        commits.revert(checkout, [checkout.config], ["token.py"])
    assert (repo / "token.py").exists() and fix_of(checkout.config, fid)["fix_status"] == "staged"


def test_remotes_lead_with_the_push_remote_link_to_their_pages_and_never_show_a_token(repo):
    git(repo, "remote", "add", "upstream", "https://someone:secret-token@github.com/OpenBankProject/OBP-API.git")
    git(repo, "remote", "add", "origin", "git@github.com:ada/OBP-API.git")
    git(repo, "remote", "add", "mirror", "/srv/mirror")
    shown = commits.remotes(str(repo))
    assert [r["name"] for r in shown] == ["origin", "mirror", "upstream"]
    assert shown[0]["web"] == "https://github.com/ada/OBP-API"
    assert shown[1]["web"] is None
    assert shown[2] == {"name": "upstream", "url": "https://github.com/OpenBankProject/OBP-API.git",
                        "web": "https://github.com/OpenBankProject/OBP-API"}
    assert "secret-token" not in json.dumps(shown)
