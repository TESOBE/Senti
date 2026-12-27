import json
from pathlib import Path
import os
import subprocess
from dataclasses import replace

import pytest

from senti import work
from senti import fixer
from senti.store import Store
from test_history import git
from test_recheck import finding
from senti.kinds import Toolchain
from senti.packs.obp.toolchain import TOOLCHAIN

PROPS = "obp-api/src/main/resources/props"
A, A_TEST = "obp-api/src/A.scala", "obp-api/src/ATest.scala"  # the fake fix, and its regression test
C, C_TEST = "obp-api/src/C.scala", "obp-api/src/CTest.scala"


@pytest.fixture
def trees(tmp_path):
    """A person's OBP-API checkout, and Senti's own worktree of it."""
    source = tmp_path / "OBP-API"
    (source / "obp-api/src").mkdir(parents=True)
    git(source, "init", "-q")
    git(source, "config", "user.name", "Ada")
    git(source, "config", "user.email", "ada@example.com")
    (source / "obp-api/src/A.scala").write_text("broken\n")
    (source / "obp-api/src/B.scala").write_text("mine\n")
    git(source, "add", ".")
    git(source, "commit", "-qm", "first")
    worktree = tmp_path / "OBP-API-sentinel-fixes"
    git(source, "worktree", "add", "-q", "--detach", str(worktree))
    return source, worktree


@pytest.fixture
def cfg(config, trees):
    source, worktree = trees
    return replace(config, obp_api_source=str(source), fix_worktree=str(worktree))


def claude_that(worktree, answer, change=True):
    def run(*args, **kwargs):
        if change:
            (worktree / "obp-api/src/A.scala").write_text("fixed\n")
            (worktree / "obp-api/src/ATest.scala").write_text("fails without the fix\n")  # its regression test
        args[3]("tool", f"Edit: {worktree}/obp-api/src/A.scala")
        args[3]("result", "The file has been updated.")
        return None, 0.5, answer, None
    return run


FIXED = ("Fixed: it checks.\nTests: passed: CustomerAddressTest, 9 tests.\n"
         "Regression test: ATest.scala, refuses another bank's customer.\nCommit: Update Customer Address checks the bank.")


def new_finding(cfg):
    store = Store(cfg.db_path)
    fid = finding(store)
    store.close()
    return fid


def row(cfg, fid):
    store = Store(cfg.db_path)
    try:
        return dict(store.db.execute("SELECT * FROM findings WHERE id = ?", (fid,)).fetchone())
    finally:
        store.close()


def test_a_fix_is_staged_in_the_persons_working_tree_for_them_to_commit(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    assert (source / "obp-api/src/A.scala").read_text() == "fixed\n"
    assert fixer.git(str(source), "diff", "--cached", "--name-only").splitlines() == [A, A_TEST]  # staged: seen in the IDE
    assert fixer.git(str(worktree), "status", "--porcelain") == ""  # Senti's worktree is clean again
    f = row(cfg, fid)
    assert f["fix_message"] == "Fix: Update Customer Address checks the bank" and json.loads(f["fix_files"]) == [A, A_TEST]
    store = Store(cfg.db_path)
    kinds = [s["kind"] for s in fixer.log_of(store, fid)]
    store.close()
    assert "tool" in kinds and "result" in kinds and kinds.count("sentinel") >= 3  # the full log, as it happened
    assert fixer.waiting(cfg).startswith(f"#{fid} is staged")  # the next fix waits
    fixer.git(str(source), "commit", "-qm", "Address update checks the bank")
    assert fixer.waiting(cfg) is None
    f = row(cfg, fid)
    assert f["status"] == "fixed" and f["fix_status"] == "committed" and fixer.waiting(cfg) is None


def test_stage_and_commit_from_the_page_commit_only_when_pressed(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    assert fixer.fix(cfg, fid) == "staged"
    assert fixer.git(str(source), "log", "--format=%s") == "first"  # nothing committed until Commit is pressed
    (source / "obp-api/src/A.scala").write_text("fixed, and tidied in the IDE\n")
    assert fixer.stage(cfg, fid) == {"staged": [A, A_TEST]}
    (source / "obp-api/src/B.scala").write_text("something else\n")
    fixer.git(str(source), "add", "obp-api/src/B.scala")
    with pytest.raises(ValueError, match="B.scala"):  # never commits anything but the fix
        fixer.commit(cfg, fid)
    fixer.git(str(source), "restore", "--staged", "obp-api/src/B.scala")
    assert fixer.commit(cfg, fid)["fix_status"] == "committed"
    assert fixer.git(str(source), "log", "-1", "--format=%B") == "Fix: Update Customer Address checks the bank"  # one line
    assert fixer.git(str(source), "show", "HEAD:obp-api/src/A.scala") == "fixed, and tidied in the IDE"
    assert fixer.git(str(source), "status", "--porcelain") == "M obp-api/src/B.scala"  # theirs, left alone
    f = row(cfg, fid)
    assert (f["status"], f["fix_status"]) == ("fixed", "committed") and fixer.waiting(cfg) is None


def test_a_fix_only_unstaged_in_the_ide_is_still_there_to_stage(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    assert fixer.fix(cfg, fid) == "staged"
    git(source, "restore", "--staged", A, A_TEST)  # unstaged, still changed
    assert fixer.waiting(cfg).startswith(f"#{fid} is staged") and row(cfg, fid)["fix_status"] == "staged"
    with pytest.raises(ValueError, match="press Stage"):
        fixer.commit(cfg, fid)
    fixer.stage(cfg, fid)
    assert fixer.unstage(cfg, fid) == {"unstaged": [A, A_TEST]}
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == ""
    assert (source / "obp-api/src/A.scala").read_text() == "fixed\n"  # still changed
    assert row(cfg, fid)["fix_status"] == "staged" and fixer.waiting(cfg).startswith(f"#{fid}")
    fixer.stage(cfg, fid)
    assert fixer.commit(cfg, fid)["fix_status"] == "committed"


def test_commit_uses_the_persons_edited_message_made_one_line(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    assert fixer.fix(cfg, fid) == "staged"
    with pytest.raises(ValueError, match="empty"):
        fixer.commit(cfg, fid, "   ")
    assert fixer.commit(cfg, fid, "fix: Update Customer Address\n  checks the bank ")["fix_status"] == "committed"
    assert fixer.git(str(source), "log", "-1", "--format=%B") == "fix: Update Customer Address checks the bank"
    assert row(cfg, fid)["fix_message"] == "fix: Update Customer Address checks the bank"


def test_whether_a_fix_is_staged_unstaged_or_partly():
    files = ["a", "b"]
    assert [fixer.index_state(files, c) for c in ({"a", "b", "x"}, set(), {"a"})] == ["staged", "unstaged", "partly"]


def test_a_fix_unstaged_then_undone_in_the_ide_is_discarded(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    git(source, "restore", "--staged", A, A_TEST)
    git(source, "restore", A)
    (source / A_TEST).unlink()
    assert fixer.waiting(cfg) is None and row(cfg, fid)["fix_status"] == "discarded"


def test_discard_takes_the_fix_back_out(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    assert fixer.take_back(cfg, fid) == {"fix_status": "discarded"}
    assert (source / "obp-api/src/A.scala").read_text() == "broken\n"
    assert fixer.git(str(source), "status", "--porcelain") == ""
    assert row(cfg, fid)["status"] == "open"


def test_a_fix_never_touches_a_file_the_person_is_changing(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    (source / "obp-api/src/A.scala").write_text("my own edit\n")
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "failed"
    assert (source / "obp-api/src/A.scala").read_text() == "my own edit\n"
    assert "it does not apply to your working tree" in row(cfg, fid)["fix"]


def test_a_fix_that_does_not_compile_is_thrown_away(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: "error: not found")
    assert fixer.fix(cfg, fid) == "failed"
    assert (worktree / "obp-api/src/A.scala").read_text() == "broken\n"
    assert (source / "obp-api/src/A.scala").read_text() == "broken\n"
    assert row(cfg, fid)["status"] == "open"


def test_not_an_issue_changes_nothing(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, "Not an issue: it already checks.", change=False))
    assert fixer.fix(cfg, fid) == "skipped"
    f = row(cfg, fid)
    assert f["status"] == "open" and f["fix"] == "Not an issue: it already checks."


def test_already_fixed_changes_nothing_and_moves_the_finding_to_done(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    answer = "Already fixed: by 7171cd85b (2026-11-16, Ada): it refuses an amount not above 0."
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, answer, change=False))
    assert fixer.fix(cfg, fid) == "skipped"
    f = row(cfg, fid)
    assert f["status"] == "fixed" and f["fix"] == answer
    store = Store(cfg.db_path)
    fb = store.db.execute("SELECT comment, from_sentinel FROM feedback WHERE finding_id = ?", (fid,)).fetchone()
    assert fb["comment"] == f"Fix this: {answer}" and fb["from_sentinel"] == 1  # not learnt from


def test_the_answer_is_read_from_its_outcome_line_whatever_comes_before(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, "I've fixed it in both places.\n\n" + FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    assert row(cfg, fid)["fix"].startswith("Fixed: it checks.")


def test_at_the_usage_limit_the_finding_goes_back_to_the_head_of_the_queue(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    def limited(*args, **kwargs):
        (worktree / "obp-api/src/A.scala").write_text("half done\n")
        return "Claude Code stopped: error_during_execution", 0.0, "You've hit your limit · resets 3pm", None
    monkeypatch.setattr(fixer, "run_claude", limited)
    assert fixer.fix(cfg, fid) == "paused"
    assert (worktree / "obp-api/src/A.scala").read_text() == "broken\n"
    f = row(cfg, fid)
    assert f["fix_status"] == "queued" and f["fix"].startswith("Paused at Claude's usage limit") and f["fix_front"]


def test_the_queue_waits_while_the_person_has_staged_changes(cfg, trees):
    source, _ = trees
    (source / "obp-api/src/B.scala").write_text("mine, changed\n")
    git(source, "add", ".")
    assert fixer.waiting(cfg).startswith("your working tree has staged changes")


class Stop(Exception):
    """Ends a worker loop in a test."""


def test_a_paused_queue_waits_until_it_is_resumed(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    assert not fixer.paused() and fixer.waiting(cfg) is None
    assert fixer.pause() == {"paused": True}
    assert fixer.paused() and fixer.waiting(cfg).startswith("the queue is paused")
    assert fixer.unpause(cfg) == {"paused": False}
    assert not fixer.paused() and fixer.waiting(cfg) is None


def test_no_fix_starts_while_the_queue_is_paused(cfg, monkeypatch):
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    fixer.queue(cfg, fid)
    fixer.pause()
    fixed = []
    monkeypatch.setattr(fixer, "fix", lambda config, finding_id: fixed.append(finding_id))
    monkeypatch.setattr(fixer.time, "sleep", lambda seconds: (_ for _ in ()).throw(Stop()))
    with pytest.raises(Stop):
        fixer._work(cfg)
    assert fixed == [] and row(cfg, fid)["fix_status"] == "queued"


def test_a_fix_that_waited_for_the_lock_does_not_start_if_the_queue_was_paused_meanwhile(cfg, monkeypatch):
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    fixer.queue(cfg, fid)
    looks = []
    def waiting(config):  # not paused when the worker first looks; paused while it waits for the lock
        looks.append(1)
        if len(looks) > 1:
            raise Stop()
        fixer.pause()
        return None
    monkeypatch.setattr(fixer, "waiting", waiting)
    # The worker outlives an error while deciding (it looks again after a sleep): the sleep ends the test
    monkeypatch.setattr(fixer.time, "sleep", lambda seconds: (_ for _ in ()).throw(Stop()))
    fixed = []
    monkeypatch.setattr(fixer, "fix", lambda config, finding_id: fixed.append(finding_id))
    with pytest.raises(Stop):
        fixer._work(cfg)
    assert fixed == []


def test_resuming_the_queue_starts_working_through_it(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(fixer, "start", lambda config: started.append(config.name))
    fixer.pause()
    fixer.unpause(cfg)
    assert started == [cfg.name]


def test_queueing_works_through_the_queue_in_the_background(cfg, monkeypatch):
    fid = new_finding(cfg)
    started = []
    monkeypatch.setattr(fixer.threading, "Thread",
                        lambda target, args, **kw: type("T", (), {"start": lambda self: started.append(args)})())
    assert fixer.queue(cfg, fid) == {"fix_status": "queued", "already": False}
    assert fixer.queue(cfg, fid) == {"fix_status": "queued", "already": True}  # once is enough, and the page says so
    assert len(started) == 1
    work.end(fixer.QUEUE_WORK, cfg.name)


def test_all_queued_fixes_switch_to_and_from_without_tests_keeping_their_place(cfg, monkeypatch):
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    fixer.queue(cfg, fid)
    store = Store(cfg.db_path)
    queued_at = store.db.execute("SELECT fix_at FROM findings WHERE id = ?", (fid,)).fetchone()[0]
    assert fixer.set_queued_tests(cfg, False) == {"switched": 1}
    row = store.db.execute("SELECT fix_tests, fix_at FROM findings WHERE id = ?", (fid,)).fetchone()
    assert tuple(row) == (0, queued_at)
    fixer.set_queued_tests(cfg, True)
    assert store.db.execute("SELECT fix_tests FROM findings WHERE id = ?", (fid,)).fetchone()[0] == 1
    store.close()


def test_the_claude_command_may_only_edit_the_worktree_source(config, cfg, trees):
    _, worktree = trees
    cmd = fixer.command(cfg, "prompt")
    tools = cmd[cmd.index("--allowedTools") + 1:cmd.index("--add-dir")]
    assert f"Edit(/{worktree}/obp-api/src/**)" in tools
    # The release notes by their own path, and OBP-API's plain English check, which its CLAUDE.md asks for
    assert f"Edit(/{worktree}/release_notes.md)" in tools
    assert f"Bash(python3 {worktree}/scripts/plain_english_check.py *)" in tools
    assert "release_notes.md" in fixer.fix_paths(str(worktree), fixer.toolchain_of(cfg))
    assert not any(t.startswith("Bash(git") and (" commit" in t or " push" in t) for t in tools)
    assert fixer.unavailable_reason(replace(config, obp_api_source="")) is not None
    assert fixer.unavailable_reason(cfg) is None


def test_a_fix_may_change_the_dockerfiles_and_needs_no_tests_when_it_changes_only_them(cfg, trees):
    _, worktree = trees
    (Path(worktree) / ".github").mkdir(exist_ok=True)
    (Path(worktree) / ".github" / "Dockerfile_PreBuild").write_text("FROM eclipse-temurin:25-jre-alpine\n")
    (Path(worktree) / ".github" / "workflow.yml").write_text("x\n")
    fixer.git(worktree, "add", ".github")
    cmd = fixer.command(cfg, "prompt")
    tools = cmd[cmd.index("--allowedTools") + 1:cmd.index("--add-dir")]
    # The Dockerfile by its own path, and nothing else under .github
    assert f"Edit(/{worktree}/.github/Dockerfile_PreBuild)" in tools
    assert not any("workflow" in t or t.endswith("/.github/**)") for t in tools)
    assert ".github/Dockerfile_PreBuild" in fixer.fix_paths(worktree, fixer.toolchain_of(cfg))
    assert fixer.only_dockerfiles("M .github/Dockerfile_PreBuild\n M development/docker/Dockerfile")
    assert not fixer.only_dockerfiles(" M .github/Dockerfile_PreBuild\n M obp-api/src/A.scala")
    assert not fixer.only_dockerfiles("")


def test_a_checkout_git_refuses_is_unavailable_with_the_reason(config, tmp_path):
    # A .git folder that git will not work in (as when it refuses a checkout owned by another user): the page
    # says why, instead of the queue failing on its first git command.
    (tmp_path / "broken" / ".git").mkdir(parents=True)
    reason = fixer.unavailable_reason(replace(config, obp_api_source=str(tmp_path / "broken")))
    assert reason is not None and "git" in reason


def test_a_commit_message_is_one_line_without_a_number_and_not_cut_mid_sentence():
    title = {"title": "PUT /obp/v3.1.0/banks/BANK_ID/customers/CUSTOMER_ID/addresses/ID overwrites any address"}
    assert fixer.commit_message("Fixed: x.\nCommit: Fix: #61 balances  need a view.", title) == "Fix: 61 balances need a view"
    assert fixer.commit_message("Fixed: x.\nCommit: Balances need a view", title) == "Fix: Balances need a view"
    assert fixer.commit_message("Fixed: x.", title) == "Fix: " + title["title"]  # whole, not cut
    over = "Fix: Make sure that Create Payee Lookup needs a payment view and is limited per user"
    assert len(over) > fixer.COMMIT_MAX and fixer.commit_message(f"Fixed: x.\nCommit: {over}", title) == over
    long = fixer.commit_message("Fixed: x.\nCommit: " + "word " * 200, title)
    assert len(long) <= fixer.MESSAGE_MAX and "\n" not in long and long.startswith("Fix: word")


def test_the_full_log_has_tool_results_and_edits_but_the_analysts_steps_do_not():
    from senti.analyst import describe
    edit = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "A.scala", "old_string": "a", "new_string": "b"}}]}}
    result = {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": [{"type": "text", "text": "BUILD SUCCESS"}]}]}}
    assert describe(edit, full=True) == [("tool", "Edit: A.scala\n- a\n+ b")]
    assert describe(result, full=True) == [("result", "BUILD SUCCESS")]
    assert describe(edit) == [("tool", "Edit: A.scala")] and describe(result) == []


def test_a_fix_committed_or_taken_out_outside_sentinel_lets_the_queue_go_on(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    committed, taken_out = new_finding(cfg), new_finding(cfg)
    assert fixer.fix(cfg, committed) == "staged"
    git(source, "commit", "-qm", "Committed in the IDE")
    assert fixer.waiting(cfg) is None
    f = row(cfg, committed)
    assert f["fix_status"] == "committed" and f["fix_message"] == "Committed in the IDE" and f["status"] == "fixed"
    (source / "obp-api/src/A.scala").write_text("broken\n")  # back to how it was, for the next fix to change
    (source / A_TEST).unlink()  # and without its test, for the next fix to add
    git(source, "commit", "-qam", "back")
    assert fixer.fix(cfg, taken_out) == "staged"
    git(source, "reset", "-q", "--hard")  # taken out with git, not Discard
    assert fixer.waiting(cfg) is None and row(cfg, taken_out)["fix_status"] == "discarded"


def test_a_fix_made_only_by_a_by_hand_script_waits_for_the_script_and_is_never_taken_as_reverted(tmp_path):
    source = tmp_path / "checkout"
    source.mkdir()

    def commit(message, when):
        dated = {**os.environ, "GIT_AUTHOR_DATE": f"{when} +0000", "GIT_COMMITTER_DATE": f"{when} +0000"}
        subprocess.run(["git", "-C", str(source), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", message],
                       check=True, capture_output=True, env=dated)

    git(source, "init", "-q")
    (source / "log.ts").write_text("as it was\n")
    git(source, "add", ".")
    commit("start", 1_700_000_000)
    staged_at = 1_800_000_000  # when the fix was staged, its script saved for the person to run
    # Nothing staged and the script not run yet: it waits, it was not reverted
    assert fixer.settled(str(source), "", ["log.ts"], staged_at) is None
    # The script ran: its change is in the working tree, not committed yet
    (source / "log.ts").write_text("one line\n")
    assert fixer.settled(str(source), "", ["log.ts"], staged_at) is None
    # Committed after the fix was staged
    commit("One line per log message", staged_at + 5)
    became = fixer.settled(str(source), "", ["log.ts"], staged_at)
    assert became[0] == "committed" and became[3] == "One line per log message"


def test_a_fix_committed_while_the_queue_is_paused_is_recorded_as_committed(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    fid = new_finding(cfg)
    assert fixer.fix(cfg, fid) == "staged"
    fixer.pause()  # paused, then committed with git (a rebase, say)
    git(source, "commit", "-qm", "Committed while paused")
    assert fixer.waiting(cfg).startswith("the queue is paused")  # nothing new starts
    f = row(cfg, fid)
    assert f["fix_status"] == "committed" and f["fix_message"] == "Committed while paused"  # but To commit is cleared


def test_test_files_are_known_in_each_kinds_layout():
    for path in ("obp-api/src/test/scala/code/api/v6_0_0/CustomerTest.scala", "app/tests/routes.ts", "a/__tests__/b.ts",
                 "svc/handler_test.go", "src/senti/test_fixer.py", "src/lib/api.test.ts", "src/lib/api.spec.ts",
                 "src/CustomerSpec.scala", "src/CustomerSuite.scala"):
        assert fixer.changes_a_test(f" M {path}"), path
    for path in ("obp-api/src/main/scala/code/api/Customer.scala", "src/lib/contest.ts", "src/testing.py"):
        assert not fixer.changes_a_test(f" M {path}"), path
    assert fixer.changes_a_test("M obp-api/src/A.scala\n?? obp-api/src/ATest.scala")


def test_a_fix_without_a_regression_test_is_not_staged_and_says_why(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    def run(*args, **kwargs):
        (worktree / A).write_text("fixed\n")  # the fix alone, no test
        return None, 0.5, FIXED, None
    monkeypatch.setattr(fixer, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "failed"
    assert (source / A).read_text() == "broken\n" and fixer.git(str(worktree), "status", "--porcelain") == ""
    assert row(cfg, fid)["fix"].startswith("Not staged, because the fix adds no test that would catch the bug again")


def test_a_fix_no_test_can_reach_is_staged_with_the_reason(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    answer = FIXED.replace("Regression test: ATest.scala, refuses another bank's customer.",
                           "Regression test: none: the change is to a log message, which no test reads.")
    def run(*args, **kwargs):
        (worktree / A).write_text("fixed\n")
        return None, 0.5, answer, None
    monkeypatch.setattr(fixer, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    assert "Regression test: none: the change is to a log message" in row(cfg, fid)["fix"]  # for the reviewer to judge


def test_the_prompt_asks_for_a_regression_test_with_or_without_running_tests(cfg, trees):
    _, worktree = trees
    for tests in (True, False):
        text = fixer.prompt({"title": "t", "evidence": "e", "hypothesis": "h", "files": "f", "suggested_fix": "s"},
                            str(worktree), TOOLCHAIN, tests=tests)
        assert "regression test" in text and "fails on the code as it was and passes with your change" in text
        assert "Regression test: <the test file" in text and fixer.NO_TEST in text


def test_a_fix_whose_tests_did_not_pass_is_not_staged_and_says_why(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    answer = ("Fixed: it checks the bank now.\nTests: did not pass: another test run held the test server's port, so "
              "CustomerTest could not start.\nCommit: Get Customer checks the bank")
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, answer))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "failed"
    assert (source / "obp-api/src/A.scala").read_text() == "broken\n"
    f = row(cfg, fid)
    assert f["fix"].startswith("Not staged, because the tests did not pass.\nFixed: it checks the bank now.\nTests: did not")
    assert "Commit:" not in f["fix"]
    # The page leads with what happened and which test failed, then the rest of what Senti said
    assert fixer.not_staged(f["fix_status"], f["fix"]) == {
        "lead": "Built, but not staged: a test failed.",
        "failed": "another test run held the test server's port, so CustomerTest could not start.",
        "rest": "Fixed: it checks the bank now."}


def test_a_fix_no_test_can_reach_may_leave_the_tests_unrun_and_tests_not_run_are_not_called_failed(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    answer = (f"Fixed: the hand-run main method held two real tokens, so it is gone.\nTests: not run: no test reaches "
              f"the change\n{fixer.NO_TEST} the method is run by hand and no suite calls it.\nCommit: Remove the tokens")
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, answer))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) != "failed"
    said = f"{fixer.NOT_STAGED_TESTS}\nFixed: it checks the bank now.\nTests: not run: the build took too long."
    assert fixer.not_staged("failed", said) == {
        "lead": "Built, but not staged: the tests were not run.", "failed": None,
        "rest": "Fixed: it checks the bank now.\nTests: not run: the build took too long."}


def test_a_fix_without_a_regression_test_is_shown_as_built_but_not_staged():
    said = f"{fixer.NOT_STAGED_NO_TEST}\nFixed: it checks the bank now.\nTests: passed: 3 tests."
    assert fixer.not_staged("failed", said) == {
        "lead": "Built, but not staged: the change adds no test that would catch the bug again.",
        "failed": None, "rest": "Fixed: it checks the bank now.\nTests: passed: 3 tests."}


def test_a_fix_that_failed_for_other_reasons_or_was_never_tried_is_not_shown_as_built():
    assert fixer.not_staged("failed", "Not fixed: the worktree could not be made ready.") is None
    assert fixer.not_staged("failed", "Could not stage it: your checkout has changes to A.scala.\nFixed: x") is None
    assert fixer.not_staged("skipped", "Not an issue: the bank is checked already.") is None
    assert fixer.not_staged(None, None) is None
    # Tried again: while it is queued or being fixed, the old reason no longer leads
    assert fixer.not_staged("queued", f"{fixer.NOT_STAGED_TESTS}\nFixed: x") is None


def test_claude_follows_the_comments_people_saved_on_the_finding(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    store = Store(cfg.db_path)
    store.add_feedback(fid, "comment", "Use 404, not 400", 7)
    store.add_feedback(fid, "fixed", "Fix this: committed abc on develop: x", 7)  # Senti's own note: not passed on
    store.db.execute("UPDATE findings SET status = 'open' WHERE id = ?", (fid,))
    store.commit()
    assert row(cfg, fid)["status"] == "open"
    store.add_feedback(fid, "comment", "Leave v4.0.0 alone", 7)
    store.commit()
    assert row(cfg, fid)["status"] == "open"  # a comment changes nothing else
    assert fixer.comments_of(store, fid) == ["Use 404, not 400", "Leave v4.0.0 alone"]
    store.close()
    prompts = []
    def run(*args, **kwargs):
        prompts.append(args[0][args[0].index("-p") + 1])
        return claude_that(worktree, "Not an issue: x.", change=False)(*args, **kwargs)
    monkeypatch.setattr(fixer, "run_claude", run)
    fixer.fix(cfg, fid)
    assert "- Use 404, not 400\n- Leave v4.0.0 alone\n" in prompts[0] and "committed abc" not in prompts[0]


def test_fix_this_without_tests_stages_a_fix_whose_tests_were_not_run(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    work.begin(fixer.QUEUE_WORK, cfg.name)  # no worker thread: the fix is made here
    fixer.queue(cfg, fid, tests=False)
    work.end(fixer.QUEUE_WORK, cfg.name)
    prompts = []
    answer = "Fixed: it checks.\nTests: not run: CustomerTest, a new scenario for CI.\nCommit: Fix: Make sure that it checks"
    def run(*args, **kwargs):
        prompts.append(args[0][args[0].index("-p") + 1])
        return claude_that(worktree, answer)(*args, **kwargs)
    monkeypatch.setattr(fixer, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    assert "do not run any tests" in prompts[0] and "-DwildcardSuites" not in prompts[0]
    assert "Tests: not run" in row(cfg, fid)["fix"]


def test_a_fix_the_person_changed_before_committing_counts_as_committed(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    (source / "obp-api/src/A.scala").write_text("fixed my way\n")
    fixer.git(str(source), "add", "obp-api/src/A.scala")
    fixer.git(str(source), "commit", "-qm", "Check the bank")
    assert fixer.waiting(cfg) is None
    f = row(cfg, fid)
    assert (f["status"], f["fix_status"], f["fix_message"]) == ("fixed", "committed", "Check the bank")


def test_fix_the_build_puts_a_finding_of_the_failure_at_the_head_of_the_queue(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    queued = new_finding(cfg)
    fixer.queue(cfg, queued)
    monkeypatch.setattr(fixer.build, "failure", lambda config: {
        "key": "build:ada/OBP-API:develop:Build:5", "run_id": 5, "name": "Build", "sha": "abcdef1234567",
        "url": "https://github.com/x", "repo": "ada/OBP-API", "branch": "develop", "details": "Job compile failed."})
    fid = fixer.fix_the_build(cfg)["finding_id"]
    assert fixer._next(cfg) == fid
    f = row(cfg, fid)
    assert f["title"] == "Fix the build: Build fails at abcdef123" and "Job compile failed." in f["evidence"]
    monkeypatch.setattr(fixer.build, "failure", lambda config: None)
    with pytest.raises(ValueError):
        fixer.fix_the_build(cfg)


def test_a_failing_build_is_queued_for_fixing_by_itself_unless_the_person_put_it_off(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    queued = new_finding(cfg)
    fixer.queue(cfg, queued)
    failed = {"key": "build:ada/OBP-API:develop:Build:5", "run_id": 5, "name": "Build", "sha": "abcdef1234567",
              "url": "https://github.com/x", "repo": "ada/OBP-API", "branch": "develop", "details": "Job compile failed."}
    store = Store(cfg.db_path)
    fid = store.upsert_finding(fixer.build.as_finding(failed))
    store.commit()
    store.close()
    assert fixer.fix_failing_builds(cfg) == [fid]
    assert fixer._next(cfg) == fid  # ahead of the finding queued first
    assert fixer.fix_failing_builds(cfg) == []  # already queued
    store = Store(cfg.db_path)
    store.db.execute("UPDATE findings SET fix_status = 'failed', status = 'later' WHERE id = ?", (fid,))
    store.commit()
    store.close()
    assert fixer.fix_failing_builds(cfg) == []  # put off by the person
    store = Store(cfg.db_path)
    store.db.execute("UPDATE findings SET status = 'open' WHERE id = ?", (fid,))
    store.commit()
    store.close()
    assert fixer.fix_failing_builds(cfg) == [fid]  # a fix that did not work is tried again


def build_finding(cfg):
    failed = {"key": "build:ada/OBP-API:develop:Build:5", "run_id": 5, "name": "Build", "sha": "eb66ac61c0000",
              "url": "https://github.com/x", "repo": "ada/OBP-API", "branch": "develop",
              "details": "- obp-api/src/test/scala/DuplicatedMessagesTest.scala:30 OBP-35069 is twice in ErrorMessages.scala"}
    store = Store(cfg.db_path)
    fid = store.upsert_finding(fixer.build.as_finding(failed))
    store.commit()
    store.close()
    return fid


IN_3010 = {"number": 3010, "url": "https://github.com/OpenBankProject/OBP-API/pull/3010", "author": "hongwei1",
           "text": "Already being fixed in pull request #3010 by hongwei1: give the consent access storage error its own code, OBP-35070"}


def test_a_failing_build_an_open_pull_request_already_fixes_is_not_queued_and_says_which(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    fid = build_finding(cfg)
    monkeypatch.setattr(fixer.build, "fixed_in_pull_request", lambda config, finding: IN_3010)
    assert fixer.fix_failing_builds(cfg) == []
    f = row(cfg, fid)
    assert (f["status"], f["fix_status"]) == ("open", "elsewhere")
    assert f["fix"] == IN_3010["text"] + "\nhttps://github.com/OpenBankProject/OBP-API/pull/3010"
    fixer.queue(cfg, fid)  # the person wants it fixed here anyway: Fix this still works
    assert row(cfg, fid)["fix_status"] == "queued" and fixer._next(cfg) == fid


def test_an_unrelated_pull_request_or_github_not_answering_still_queues_the_fix(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    fid = build_finding(cfg)
    def down(url, text=False):
        raise fixer.build.httpx.ConnectError("GitHub does not answer")
    monkeypatch.setattr(fixer.build, "_get", down)
    assert fixer.fix_failing_builds(cfg) == [fid]
    assert row(cfg, fid)["fix_status"] == "queued"


def test_a_build_fix_senti_queued_looks_again_before_it_starts_but_a_persons_does_not(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    fid = build_finding(cfg)
    monkeypatch.setattr(fixer.build, "fixed_in_pull_request", lambda config, finding: None)
    assert fixer.fix_failing_builds(cfg) == [fid]
    monkeypatch.setattr(fixer.build, "fixed_in_pull_request", lambda config, finding: IN_3010)  # opened since
    assert fixer.fix(cfg, fid) == "elsewhere"
    assert row(cfg, fid)["fix_status"] == "elsewhere" and fixer._next(cfg) is None
    fixer.queue(cfg, fid)
    asked = []
    monkeypatch.setattr(fixer.build, "fixed_in_pull_request", lambda config, finding: asked.append(finding) or IN_3010)
    monkeypatch.setattr(fixer, "ready_worktree", lambda config, log: "the test stops here")
    assert fixer.fix(cfg, fid) == "failed"  # the person pressed Fix this: it goes ahead, without asking GitHub
    assert asked == []


def test_sentinel_makes_its_worktree_with_the_props_when_first_needed(cfg, trees):
    source, worktree = trees
    git(source, "worktree", "remove", "--force", str(worktree))
    props = source / PROPS
    props.mkdir(parents=True)
    (props / "default.props").write_text("db.url=mine\n")
    fixer.make_worktree(cfg)
    assert (worktree / ".git").exists() and (worktree / "obp-api/src/A.scala").read_text() == "broken\n"
    assert (worktree / PROPS / "default.props").read_text() == "db.url=mine\n"
    assert fixer.git(str(worktree), "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached: no branch
    fixer.make_worktree(cfg)  # already there: nothing to do


def test_a_props_file_changed_in_the_checkout_reaches_the_worktree_before_a_fix(cfg, trees):
    source, worktree = trees
    props = source / PROPS
    props.mkdir(parents=True, exist_ok=True)
    (props / "test.default.props").write_text("a=1\n")
    assert fixer.copy_ignored_files(cfg) == [f"{PROPS}/test.default.props"]
    assert fixer.copy_ignored_files(cfg) == []  # the same: nothing to copy
    (props / "test.default.props").write_text("a=1\nUTILITY_OTP_INSTRUCTION_TRANSPORT=dummy\n")  # the person adds a prop
    assert fixer.copy_ignored_files(cfg) == [f"{PROPS}/test.default.props"]
    assert "UTILITY_OTP_INSTRUCTION_TRANSPORT=dummy" in (worktree / PROPS / "test.default.props").read_text()


def test_where_a_committed_fix_is_now_pushed_and_running(tmp_path):
    source = str(tmp_path / "repo")
    remote = str(tmp_path / "remote.git")
    def g(*args):
        return fixer.git(source, *args)
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    subprocess.run(["git", "init", "-q", "-b", "develop", source], check=True)
    g("config", "user.email", "t@example.com"), g("config", "user.name", "T")
    g("commit", "-q", "--allow-empty", "-m", "one")
    old = g("rev-parse", "--short", "HEAD")
    g("commit", "-q", "--allow-empty", "-m", "the fix")
    fix = g("rev-parse", "--short", "HEAD")
    assert fixer.where_committed(source, fix, old) == {"sha": fix, "pushed_to": [], "running": False}
    g("remote", "add", "origin", remote)
    g("push", "-q", "origin", "develop")
    assert fixer.where_committed(source, fix, fix) == {"sha": fix, "pushed_to": ["origin/develop"], "running": True}
    assert fixer.where_committed(source, fix, "abcdef1")["running"] is None  # a commit the checkout does not have


def test_where_a_fix_is_is_looked_up_in_git_again_only_when_the_remote_branches_move(tmp_path, monkeypatch):
    source, remote = str(tmp_path / "repo"), str(tmp_path / "remote.git")
    def g(*args):
        return fixer.git(source, *args)
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    subprocess.run(["git", "init", "-q", "-b", "develop", source], check=True)
    g("config", "user.email", "t@example.com"), g("config", "user.name", "T")
    g("commit", "-q", "--allow-empty", "-m", "the fix")
    fix = g("rev-parse", "HEAD")
    g("remote", "add", "origin", remote)
    asked = []
    real = fixer.run_git
    monkeypatch.setattr(fixer, "run_git", lambda cwd, *args, **kw: (asked.append(args[0]), real(cwd, *args, **kw))[1])
    assert fixer.where_committed(source, fix, fix) == {"sha": fix, "pushed_to": [], "running": True}
    asked.clear()
    assert fixer.where_committed(source, fix, fix)["pushed_to"] == [] and asked == []  # kept: no git at all
    real(source, "push", "-q", "origin", "develop")
    assert fixer.where_committed(source, fix, fix)["pushed_to"] == ["origin/develop"]  # the push is seen at once
    assert asked == ["branch"]  # and whether the running commit has it was kept


def test_a_fix_is_asked_for_short_plain_comments():
    text = fixer.prompt({"title": "t", "evidence": "e", "hypothesis": "h", "files": "[]", "suggested_fix": "f"}, "/w",
                        TOOLCHAIN)
    assert f"one line of at most {fixer.COMMENT_MAX} characters" in text and "plain English" in text


def test_the_rules_and_build_come_from_the_kinds_toolchain():
    text = fixer.prompt({"title": "t", "evidence": "e", "hypothesis": "h", "files": "[]", "suggested_fix": "f"}, "/w",
                        TOOLCHAIN)
    assert "4. Compile: mvn -o -q -f /w/pom.xml -pl obp-commons,obp-api test-compile" in text
    assert "python3 /w/scripts/check_lift_http4s_resource_doc_parity.py" in text and "ErrorMessages" in text
    plain = Toolchain(build=lambda w, f: ["npm", "--prefix", w], compile_goal=("run", "check"), test_goal="test -- <files>",
                      source_dirs=("src",))
    text = fixer.prompt({"title": "t", "evidence": "e", "hypothesis": "h", "files": "[]", "suggested_fix": "f"}, "/w",
                        plain)
    assert "4. Compile: npm --prefix /w run check" in text and "npm --prefix /w test -- <files>" in text
    assert "only in /w/src." in text and "ErrorMessages" not in text and "python3" not in text


def test_fix_this_is_not_offered_for_a_kind_without_a_toolchain(config, monkeypatch):
    kind = fixer.kind_of("sveltekit")
    monkeypatch.setattr(fixer, "kind_of", lambda name: replace(kind, toolchain=None))
    assert "not set up for sveltekit services" in fixer.unavailable_reason(replace(config, kind="sveltekit"))


@pytest.mark.parametrize("kind", ["sveltekit", "vue-express", "scala-http4s"])
def test_fix_this_is_offered_for_the_app_kinds_with_a_checkout(cfg, kind):
    assert fixer.unavailable_reason(replace(cfg, kind=kind)) is None


def test_a_sveltekit_app_in_a_monorepo_is_built_and_fixed_in_its_own_workspace(config):
    toolchain = fixer.toolchain_of(replace(config, kind="sveltekit", folder="apps/portal"))
    assert toolchain.command("/w") == ["npm", "--prefix", "/w", "--workspace", "apps/portal"]
    assert toolchain.source_dirs == ("apps/portal/src", "apps/portal/test", "apps/portal/tests", "packages")
    text = fixer.prompt({"title": "t", "evidence": "e", "hypothesis": "h", "files": "[]", "suggested_fix": "f"}, "/w",
                        toolchain)
    assert "4. Compile: npm --prefix /w --workspace apps/portal run build" in text and "followed by run check" in text
    assert "npm --prefix /w --workspace apps/portal exec -- vitest run" in text
    assert "/w/apps/portal/src/hooks.server.ts" in text and "{folder}" not in text


def test_a_service_at_the_top_of_its_checkout_has_no_folder_in_its_paths(config):
    toolchain = fixer.toolchain_of(replace(config, kind="scala-http4s", folder=""))
    assert toolchain.command("/w") == ["mvn", "-o", "-q", "-f", "/w/pom.xml"] and toolchain.source_dirs == ("src",)
    text = fixer.prompt({"title": "t", "evidence": "e", "hypothesis": "h", "files": "[]", "suggested_fix": "f"}, "/w",
                        toolchain)
    assert "4. Compile: mvn -o -q -f /w/pom.xml test-compile" in text and "/w/src/main/scala" in text
    assert "{folder}" not in text and "/w//" not in text


def test_node_packages_are_installed_only_when_the_lock_file_changed(tmp_path):
    from senti.kinds import node

    assert node.install(str(tmp_path)) is None  # no lock file: nothing to install
    lock = tmp_path / "package-lock.json"
    lock.write_text("{}")
    assert node.install(str(tmp_path))[:2] == ["npm", "ci"]
    installed = tmp_path / "node_modules" / ".package-lock.json"
    installed.parent.mkdir()
    installed.write_text("{}")
    assert node.install(str(tmp_path)) is None
    os.utime(lock, (installed.stat().st_mtime + 10,) * 2)
    assert node.install(str(tmp_path))[:2] == ["npm", "ci"]


def test_a_failed_prepare_stops_the_fix_before_claude_runs(cfg, monkeypatch):
    toolchain = replace(TOOLCHAIN, prepare=lambda w: ["false"])
    monkeypatch.setattr(fixer, "toolchain_of", lambda c: toolchain)
    monkeypatch.setattr(fixer, "run_claude", lambda *a, **k: pytest.fail("Claude ran"))
    store = Store(cfg.db_path)
    finding_id = finding(store)
    store.close()
    assert fixer.fix(cfg, finding_id) == "failed"
    store = Store(cfg.db_path)
    assert "could not prepare its worktree (false)" in store.db.execute(
        "SELECT fix FROM findings WHERE id = ?", (finding_id,)).fetchone()[0]
    store.close()


def test_an_apps_fixes_are_made_in_a_worktree_of_its_own_checkout(monkeypatch, tmp_path):
    from senti import config as config_module

    setup = tmp_path / "senti.toml"
    setup.write_text(
        '[system]\nname = "obp"\n'
        '[[service]]\nname = "obp-api"\nkind = "obp-api"\nsource = "/src/OBP-API"\n'
        '[[service]]\nname = "portal"\nkind = "sveltekit"\nsource = "/src/OBP-Frontend"\n'
        '[[environment]]\nname = "local"\n'
        '[[instance]]\nid = "local"\nservice = "obp-api"\nenvironment = "local"\nurl = "http://localhost:8080"\n'
        'credentials = "LOCAL_OIDC"\n')
    monkeypatch.setenv("SENTI_SETUP", str(setup))
    monkeypatch.setattr(config_module, "_app_urls", lambda parent: {"portal": "http://localhost:5174"})
    monkeypatch.setattr(config_module, "kept_directory", lambda c, urls=None: {"portal": "http://localhost:5174"})
    assert config_module.Config.from_env("local").fix_worktree == "/src/OBP-API-sentinel-fixes"
    portal = config_module.Config.from_env("local-portal")
    assert portal.fix_worktree == "/src/OBP-Frontend-sentinel-fixes" and portal.folder == "apps/portal"


def test_only_claude_codes_own_words_mean_the_usage_limit():
    # What Claude Code says at the limit pauses the queue
    assert fixer.at_usage_limit("Claude Code stopped: success", "Claude AI usage limit reached|1764763200")
    assert fixer.at_usage_limit("Claude Code stopped: success", "You've hit your limit · resets 5pm")
    assert fixer.at_usage_limit('API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}', None)
    # A run that worked, or failed for another reason, does not, even when Claude's answer is about rate limits
    assert not fixer.at_usage_limit(None, "Claude AI usage limit reached")
    assert not fixer.at_usage_limit("Claude Code stopped: error_max_budget_usd", "The rate limit in RateLimitingUtil is checked twice. " * 20)
    assert not fixer.at_usage_limit("Timed out after 45 minutes", None)
    assert not fixer.at_usage_limit("Claude Code stopped: error_during_execution", "Fixed: the rate-limit header")


def findings(cfg, n):
    """`n` different findings."""
    store = Store(cfg.db_path)
    try:
        return [finding(store, key=f"k{i}") for i in range(n)]
    finally:
        store.close()


def claude_editing(worktree, name, text="fixed\n"):
    """Claude, fixing by writing `text` into obp-api/src/`name`."""
    def run(*args, **kwargs):
        (worktree / "obp-api/src" / name).write_text(text)
        (worktree / "obp-api/src" / name.replace(".", "Test.", 1)).write_text(text)  # its regression test
        return None, 0.5, FIXED, None
    return run


def test_while_a_fix_is_staged_the_next_ones_are_prepared_in_the_background_up_to_fix_ahead(cfg, trees, monkeypatch):
    source, worktree = trees
    cfg = replace(cfg, fix_ahead=3)  # SENTINEL_FIX_AHEAD
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    first, *others = findings(cfg, 5)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala"))
    assert fixer.fix(cfg, first) == "staged"
    for fid in others:
        fixer.queue(cfg, fid)
    assert fixer._job(cfg) == ("prepare", others[0])  # the person's working tree is busy: prepare, do not stage
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    assert fixer.fix(cfg, others[0], stage=False) == "ready"
    assert not (source / "obp-api/src/C.scala").exists()  # only kept as a patch: the working tree has the first fix only
    assert row(cfg, others[0])["fix_base"] == fixer.git(str(source), "rev-parse", "HEAD")
    for fid in others[1:3]:
        fixer.fix(cfg, fid, stage=False)
    assert fixer._ready(cfg) == others[:3]
    assert fixer._job(cfg) is True  # three ahead: the fourth waits
    assert fixer._job(replace(cfg, fix_ahead=4)) == ("prepare", others[3])  # with one more allowed, it is prepared
    assert fixer.queue(cfg, others[0])["already"]  # Fix this again on a prepared fix adds nothing


def test_a_prepared_fix_is_staged_once_the_persons_working_tree_is_free(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    first, second = findings(cfg, 2)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala"))
    fixer.fix(cfg, first)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    fixer.fix(cfg, second, stage=False)
    assert fixer._job(cfg) is True  # nothing queued: the prepared fix waits for the staged one to be committed
    fixer.git(str(source), "commit", "-qm", "The first fix")  # the working tree moved on: C.scala still applies
    assert fixer._job(cfg) == ("stage", second)
    assert fixer.stage_ready(cfg, second) == "staged"
    assert (source / "obp-api/src/C.scala").read_text() == "fixed\n"
    assert fixer.git(str(source), "diff", "--cached", "--name-only").splitlines() == [C, C_TEST]
    assert row(cfg, second)["fix_message"] == "Fix: Update Customer Address checks the bank"


def test_a_prepared_fix_shows_as_moving_to_to_commit_while_senti_stages_it(cfg, trees, monkeypatch):
    source, worktree = trees
    first, second = findings(cfg, 2)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala"))
    fixer.fix(cfg, first)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    fixer.fix(cfg, second, stage=False)
    fixer.git(str(source), "commit", "-qm", "The first fix")
    monkeypatch.setattr(fixer, "touched_since", lambda *a: True)  # the commit changed the fix's files: compile again
    seen = []
    monkeypatch.setattr(fixer, "compiles", lambda w, t: seen.append(row(cfg, second)["fix_status"]))
    assert fixer.stage_ready(cfg, second) == "staged"
    assert seen == ["staging"]  # while Senti compiles it again on the new commit
    assert fixer._ready(cfg) == []


def test_a_fix_senti_was_moving_to_to_commit_is_ready_again_after_a_restart(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    (finding_id,) = findings(cfg, 1)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    fixer.fix(cfg, finding_id, stage=False)
    store = Store(cfg.db_path)
    store.db.execute("UPDATE findings SET fix_status = 'staging' WHERE id = ?", (finding_id,))
    store.commit()
    store.close()
    monkeypatch.setattr(fixer, "start", lambda config: None)
    fixer.resume(cfg)
    assert row(cfg, finding_id)["fix_status"] == "ready"


def test_a_prepared_fix_that_no_longer_applies_is_fixed_again_first(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    first, second = findings(cfg, 2)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala"))
    fixer.fix(cfg, first)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala", "fixed another way\n"))
    fixer.fix(cfg, second, stage=False)  # made against the code before the first fix: both change A.scala
    fixer.git(str(source), "commit", "-qm", "The first fix")
    assert fixer.stage_ready(cfg, second) == "queued"
    f = row(cfg, second)
    assert f["fix_front"] and f["fix_patch"] is None and "fixed again" in f["fix"]
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == ""  # nothing staged
    assert fixer.git(str(worktree), "status", "--porcelain") == ""  # Senti's worktree is clean again


def test_a_fix_finished_while_the_person_staged_something_is_kept_ready_not_failed(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    fid = new_finding(cfg)
    (source / "obp-api/src/B.scala").write_text("mine, staged\n")
    fixer.git(str(source), "add", "obp-api/src/B.scala")
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala"))
    assert fixer.fix(cfg, fid) == "ready"
    assert (source / "obp-api/src/A.scala").read_text() == "broken\n"


def test_an_urgent_finding_is_fixed_and_staged_before_the_prepared_ones(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    prepared, urgent = findings(cfg, 2)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    fixer.fix(cfg, prepared, stage=False)
    fixer.queue(cfg, urgent, first=True)
    assert fixer._job(cfg) == ("finding", urgent)


def test_a_prepared_fix_can_be_thrown_away_to_queue_it_again(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    fixer.fix(cfg, fid, stage=False)
    fixer.unprepare(cfg, fid)
    assert fixer.queue(cfg, fid) == {"fix_status": "queued", "already": False}


def test_move_to_front_puts_a_queued_item_next_but_never_ahead_of_a_failing_build(cfg, monkeypatch):
    from senti import wanted
    monkeypatch.setattr(fixer, "start", lambda config: None)
    first, second, third = findings(cfg, 3)
    for finding_id in (first, second, third):
        fixer.queue(cfg, finding_id)
    store = Store(cfg.db_path)
    try:
        build_id = finding(store, key="build:ci.yml")
        store.db.execute("INSERT INTO wanted (id, ts, text, fix_status, fix_at) VALUES (1, 0, 'A feature', 'queued', 1)")
        store.commit()
    finally:
        store.close()
    times = iter(range(1000, 2000))
    monkeypatch.setattr(fixer, "now", lambda: next(times))
    monkeypatch.setattr(wanted, "now", lambda: next(times))
    assert fixer._next_item(cfg) == ("finding", first)  # queued first, all else being equal
    fixer.to_front(cfg, third)
    fixer.to_front(cfg, second)  # moved later, so it goes first
    assert fixer._next_item(cfg) == ("finding", second)
    wanted.to_front(cfg, 1)  # a feature request moved later still goes before the findings
    assert fixer._next_item(cfg) == ("feature", 1)
    fixer.queue(cfg, build_id)  # a failing build always goes first, whatever was moved after it
    store = Store(cfg.db_path)
    store.db.execute("UPDATE findings SET fix_front = NULL WHERE id = ?", (build_id,))
    store.commit()
    store.close()
    fixer.to_front(cfg, third)
    assert fixer._next_item(cfg) == ("finding", build_id)
    with pytest.raises(ValueError, match="Only a fix that is waiting in the queue"):
        fixer.to_front(cfg, findings(cfg, 4)[3])


def test_the_page_is_told_what_the_queue_is_busy_with(cfg):
    assert fixer.busy(cfg) is None
    work.begin(fixer.QUEUE_WORK, cfg.name, what="coverage", id=1, started=1000, waiting_for=None)
    assert fixer.busy(cfg)["said"] == "measuring test coverage, which runs all the tests"
    work.end(fixer.QUEUE_WORK, cfg.name)


def test_the_page_is_told_when_another_instances_queue_holds_the_lock_and_not_when_it_waits_too(cfg):
    assert fixer.elsewhere(cfg) == []
    work.begin(fixer.QUEUE_WORK, "bank-node-a-local", what="finding", id=1380, started=1000, waiting_for=None)
    work.begin(fixer.QUEUE_WORK, "other-waiting", what="feature", id=3, started=1000, waiting_for="the work of bank-node-a-local")
    work.begin(fixer.QUEUE_WORK, cfg.name, what="finding", id=7, started=1000, waiting_for="the work of bank-node-a-local")
    try:
        assert fixer.elsewhere(cfg) == [{"instance": "bank-node-a-local", "what": "finding", "said": "fixing a finding",
                                         "id": 1380, "started": 1000}]
    finally:
        for name in ("bank-node-a-local", "other-waiting", cfg.name):
            work.end(fixer.QUEUE_WORK, name)


def test_a_sonarcloud_false_positive_may_be_marked_nosonar_without_running_tests(tmp_path):
    finding = {"title": "t", "evidence": "e", "hypothesis": "h", "files": "[]", "suggested_fix": "f"}
    toolchain = TOOLCHAIN
    # Only a SonarCloud finding is told about NOSONAR
    assert "NOSONAR" in fixer.prompt({**finding, "key": "sonar:abc"}, "/w", toolchain)
    assert "NOSONAR" not in fixer.prompt({**finding, "key": "log:abc"}, "/w", toolchain)
    assert "placeholder that is not shaped like a real one" in fixer.prompt({**finding, "key": "sonar:abc"}, "/w", toolchain)
    assert "where SonarCloud reads no NOSONAR comment" in fixer.prompt({**finding, "key": "sonar:abc"}, "/w", toolchain)
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.scala").write_text('val p = "123456"\nval q = "weak" // too short\nval r = 1\n')
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x"], check=True)

    def change(text: str) -> bool:
        (repo / "a.scala").write_text(text)
        return fixer.only_nosonar(str(repo))

    assert change('val p = "123456" // NOSONAR — a made-up password for the test\n'
                  'val q = "weak" // NOSONAR — a made-up password that is too short\nval r = 1\n')
    assert not change('val p = "654321" // NOSONAR — a made-up password for the test\nval q = "weak" // too short\nval r = 1\n')
    assert not change('val p = "123456" // a made-up password\nval q = "weak" // too short\nval r = 1\n')
    assert not change('val p = "123456"\nval q = "weak" // too short\nval r = 2\n')


WORKFLOW = ".github/workflows/build.yml"


def test_a_fix_comes_with_a_script_for_what_senti_never_changes(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    (finding_id,) = findings(cfg, 1)

    def run(*args, **kwargs):
        (worktree / "obp-api/src/A.scala").write_text("fixed\n")
        (worktree / "obp-api/src/ATest.scala").write_text("fails without the fix\n")
        (worktree / fixer.BY_HAND).write_text("# Pin the action to a commit\nmkdir -p .github/workflows\n"
                                              "printf 'pinned\\n' > .github/workflows/build.yml\n")
        return None, 0.5, FIXED.replace("\nTests:", f"\nBy hand: {WORKFLOW}\nTests:"), None
    monkeypatch.setattr(fixer, "run_claude", run)
    assert fixer.fix(cfg, finding_id) == "staged"
    f = row(cfg, finding_id)
    assert json.loads(f["fix_files"]) == [A, A_TEST, WORKFLOW]
    assert "printf 'pinned" in f["fix_by_hand"] and "the fix of finding" in f["fix_by_hand"]
    assert fixer.git(str(source), "diff", "--cached", "--name-only").splitlines() == [A, A_TEST]  # the script is not run
    subprocess.run(["bash", fixer.by_hand_path(cfg, "finding", finding_id)], check=True)
    assert sorted(fixer.git(str(source), "diff", "--cached", "--name-only").splitlines()) == sorted([A, A_TEST, WORKFLOW])


def test_a_fix_that_needs_a_file_senti_may_be_allowed_to_change_stops_and_says_which(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    (finding_id,) = findings(cfg, 1)

    def run(*args, **kwargs):
        (worktree / "obp-api/src/A.scala").write_text("fixed\n")
        (worktree / "obp-api/src/ATest.scala").write_text("fails without the fix\n")
        (worktree / fixer.BY_HAND).write_text("# Add the release note\nprintf 'note\\n' >> release_notes.txt\n")
        return None, 0.5, FIXED.replace("\nTests:", "\nBy hand: release_notes.txt\nTests:"), None
    monkeypatch.setattr(fixer, "run_claude", run)
    assert fixer.fix(cfg, finding_id) == "failed"
    f = row(cfg, finding_id)
    assert f["fix"].startswith("Needs access: release_notes.txt\n") and "Allow and fix again" in f["fix"]
    assert not f["fix_by_hand"]
    assert fixer.git(str(source), "diff", "--cached", "--name-only") == ""  # not half a fix
    assert fixer.git(str(worktree), "status", "--porcelain") == ""  # thrown away, made whole next time
    assert fixer.needs_access(["release_notes.md", "crates/x/src/a.rs"]) == ["release_notes.md", "crates/x/src/a.rs"]
    assert fixer.needs_access([WORKFLOW, "release_notes.md"]) is None  # one Senti never allows: the script stays
    assert fixer.needs_access([]) is None


def test_the_queue_starts_after_a_restart_even_while_another_instance_holds_the_fix_lock(cfg, monkeypatch):
    import fcntl
    from senti.home import in_home
    started = []
    monkeypatch.setattr(fixer, "start", lambda config: started.append(config.name))
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    os.makedirs(os.path.dirname(in_home(fixer.LOCK_FILE)), exist_ok=True)
    with open(in_home(fixer.LOCK_FILE), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # another instance's worker is fixing
        fixer.resume(cfg)
    assert started == [cfg.name]


def test_an_error_while_deciding_what_to_do_next_does_not_stop_the_worker(cfg, monkeypatch):
    def refused(config):
        raise RuntimeError("git diff --cached: Unable to create index.lock: File exists")
    monkeypatch.setattr(fixer, "_job", refused)
    assert fixer._next_job(cfg) is True  # wait and look again, rather than end


def test_after_a_commit_the_next_prepared_fix_is_staged_at_once_when_its_files_were_not_touched(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    first, second = findings(cfg, 2)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala"))
    fixer.fix(cfg, first)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    fixer.fix(cfg, second, stage=False)
    monkeypatch.setattr(fixer.threading, "Thread", lambda target, args, **kw: type("T", (), {"start": lambda self: target(*args)})())

    def no_compiling(w, t):
        raise AssertionError("compiled again, though nothing changed the fix's files")
    monkeypatch.setattr(fixer, "compiles", no_compiling)
    fixer.commit(cfg, first)  # A.scala: the second fix's C.scala is untouched since it was prepared
    assert row(cfg, second)["fix_status"] == "staged"
    assert fixer.git(str(source), "diff", "--cached", "--name-only").splitlines() == [C, C_TEST]
    head = fixer.git(str(source), "rev-parse", "HEAD")
    assert not fixer.touched_since(str(source), head, head, ["obp-api/src/C.scala"])
    assert fixer.touched_since(str(source), f"{head}~1", head, ["obp-api/src/A.scala"])


def set_files(cfg, fid, files, rating=None):
    store = Store(cfg.db_path)
    store.db.execute("UPDATE findings SET files = ? WHERE id = ?", (json.dumps(files), fid))
    store.commit()
    store.close()


def test_the_efficient_order_fixes_findings_on_the_same_files_one_after_another_and_undo_puts_it_back(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer, "stage_next_now", lambda config: None)
    a1, b1, a2, c1, b2 = findings(cfg, 5)
    for fid, files in ((a1, ["x/A.scala:3"]), (b1, ["x/B.scala:1"]), (a2, ["x/A.scala:40", "x/D.scala:2"]),
                       (c1, ["x/D.scala:9"]), (b2, ["x/B.scala:7"])):
        set_files(cfg, fid, files)
        fixer.queue(cfg, fid)
    usual = fixer.queue_order(cfg)
    assert usual == [a1, b1, a2, c1, b2]  # by priority and then the order they were queued
    assert fixer.set_efficient(cfg, True)["order"] == [a1, a2, c1, b1, b2]  # A.scala, then D.scala through a2, then B.scala
    assert fixer._next(cfg) == a1 and fixer.efficient(cfg)
    assert fixer.set_efficient(cfg, False)["order"] == usual and not fixer.efficient(cfg)


def test_with_the_efficient_order_fixes_that_change_different_files_are_staged_together_and_committed_one_by_one(cfg, trees, monkeypatch):
    source, worktree = trees
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    monkeypatch.setattr(fixer.threading, "Thread", lambda target, args, **kw: type("T", (), {"start": lambda self: target(*args)})())
    first, second, third = findings(cfg, 3)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala"))
    assert fixer.fix(cfg, first) == "staged"
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "C.scala"))
    fixer.fix(cfg, second, stage=False)
    monkeypatch.setattr(fixer, "run_claude", claude_editing(worktree, "A.scala", "fixed again\n"))
    fixer.fix(cfg, third, stage=False)
    assert fixer._ready(cfg) == [second, third]
    fixer.set_efficient(cfg, True)  # C.scala is staged beside A.scala; the third changes A.scala too, so it waits
    assert row(cfg, second)["fix_status"] == "staged" and row(cfg, third)["fix_status"] == "ready"
    assert set(fixer.git(str(source), "diff", "--cached", "--name-only").splitlines()) == {A, A_TEST, C, C_TEST}
    fixer.commit(cfg, second)  # only its own file: A.scala stays staged for its own commit
    assert fixer.git(str(source), "show", "--name-only", "--format=", "HEAD").splitlines() == [C, C_TEST]
    assert fixer.git(str(source), "diff", "--cached", "--name-only").splitlines() == [A, A_TEST]
    assert row(cfg, first)["fix_status"] == "staged"
    fixer.set_efficient(cfg, False)  # Undo queue order: what is staged stays; one at a time from now on
    assert fixer.waiting(cfg, third)


def test_remove_from_queue_takes_a_waiting_fix_out_and_throws_a_prepared_one_away(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    waiting, prepared, working, other = findings(cfg, 4)
    for finding_id in (waiting, prepared, working, other):
        fixer.queue(cfg, finding_id)
    fixer.to_front(cfg, waiting)
    store = Store(cfg.db_path)
    store.db.execute("UPDATE findings SET fix_status = 'ready', fix_patch = 'diff', fix_base = 'abc' WHERE id = ?",
                     (prepared,))
    store.db.execute("UPDATE findings SET fix_status = 'running' WHERE id = ?", (working,))
    store.commit()
    store.close()
    assert fixer.unqueue(cfg, waiting) == {"removed": waiting}
    assert fixer.unqueue(cfg, prepared) == {"removed": prepared}
    store = Store(cfg.db_path)
    try:
        rows = {r["id"]: r for r in store.db.execute("SELECT * FROM findings")}
    finally:
        store.close()
    assert [rows[i]["fix_status"] for i in (waiting, prepared, working, other)] == [None, None, "running", "queued"]
    assert rows[waiting]["fix_front"] is None and rows[prepared]["fix_patch"] is None
    assert fixer.queue_order(cfg) == [other]
    with pytest.raises(ValueError, match="Only a fix that is waiting in the queue can be removed"):
        fixer.unqueue(cfg, working)
    assert fixer.queue(cfg, waiting)["fix_status"] == "queued"  # Fix this queues it again


def test_dismiss_takes_a_finding_out_of_the_queue(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)
    dismissed, snoozed = findings(cfg, 2)
    fixer.queue(cfg, dismissed)
    fixer.queue(cfg, snoozed)
    store = Store(cfg.db_path)
    try:
        store.add_feedback(dismissed, "dismissed", "Not a problem here", snooze_days=7)
        store.add_feedback(snoozed, "later", None, snooze_days=7)  # Snooze puts it off, but leaves the fix queued
        store.commit()
    finally:
        store.close()
    assert fixer.queue_order(cfg) == [snoozed]


def test_a_probe_waits_while_another_instances_queue_has_a_fix_waiting(cfg):
    store = Store(cfg.db_path)
    probe_id = store.db.execute("INSERT INTO probes (queued_at, status) VALUES (1, 'queued')").lastrowid
    store.commit()
    store.close()
    work.begin(fixer.QUEUE_WORK, cfg.name)
    work.begin(fixer.QUEUE_WORK, "obp-local", what="finding", id=5, started=1000, waiting_for=None, queued=True)
    try:
        assert fixer._next_item(cfg) != ("probe", probe_id)
        assert work.get(fixer.QUEUE_WORK, cfg.name)["queued"] is False  # this queue has no fix waiting: told to the others
        work.update(fixer.QUEUE_WORK, "obp-local", queued=False)
        assert fixer._next_item(cfg) == ("probe", probe_id)
        # Waiting for the fix lock to fix a finding counts as having one waiting
        work.update(fixer.QUEUE_WORK, "obp-local", waiting_for="the work of another Senti process")
        assert fixer.queued_elsewhere(cfg)
    finally:
        work.end(fixer.QUEUE_WORK, "obp-local")
        work.end(fixer.QUEUE_WORK, cfg.name)


def test_an_idle_queue_does_not_look_as_if_it_were_still_working_on_its_last_job(cfg, monkeypatch):
    from senti import resilience
    jobs = iter([("probe", 36), True, None])
    seen = []
    monkeypatch.setattr(fixer, "_next_job", lambda config: next(jobs))
    monkeypatch.setattr(resilience, "probe", lambda config, item_id: seen.append(dict(work.get(fixer.QUEUE_WORK, cfg.name))) or "done")
    monkeypatch.setattr(fixer.time, "sleep", lambda seconds: seen.append(dict(work.get(fixer.QUEUE_WORK, cfg.name))))
    monkeypatch.setattr(fixer, "queued_elsewhere", lambda config: False)
    work.begin(fixer.QUEUE_WORK, cfg.name)
    fixer._work(cfg)
    assert seen[0]["what"] == "probe" and seen[0]["id"] == 36  # while it probes
    assert seen[1]["what"] is None and fixer.busy(cfg) is None  # waiting for the next job: idle
    assert fixer.active() == []


def test_a_services_may_change_lets_its_fixes_change_more_without_a_restart(cfg, trees, monkeypatch, tmp_path):
    source, worktree = trees
    (Path(source) / "crates").mkdir(exist_ok=True)
    setup = tmp_path / "senti.toml"
    setup.write_text('[[service]]\nname = "obp-api"\nkind = "obp-api"\n'
                     '[[environment]]\nname = "local"\n'
                     '[[instance]]\nid = "local"\nservice = "obp-api"\nenvironment = "local"\nurl = "http://localhost:8080"\n')
    monkeypatch.setenv("SENTI_SETUP", str(setup))
    before = fixer.toolchain_of(cfg)
    assert "crates" not in before.source_dirs
    from senti.model import add_may_change
    add_may_change(setup, cfg.service, "crates")
    add_may_change(setup, cfg.service, "NOTICE")
    after = fixer.toolchain_of(cfg)
    assert after.source_dirs == before.source_dirs + ("crates",)  # a folder in the checkout
    assert after.files == before.files + ("NOTICE",)  # anything else, a single file
    tools = fixer.command(cfg, "prompt")
    assert f"Edit(/{worktree}/crates/**)" in tools and f"Edit(/{worktree}/NOTICE)" in tools


def test_focus_on_instances_holds_the_other_queues_back_while_any_of_them_has_work(cfg, monkeypatch):
    monkeypatch.setattr(fixer, "start", lambda config: None)  # their queues are played by hand below
    first, second = replace(cfg, name="bank-node-a-local"), replace(cfg, name="local-portal")
    assert fixer.focused() == [] and fixer.held_for_focus(cfg) is None
    assert fixer.focus_on(first, True) == {"focus": ["bank-node-a-local"]}
    assert fixer.focus_on(second, True) == {"focus": ["bank-node-a-local", "local-portal"]}
    assert fixer.held_for_focus(first) is None and fixer.held_for_focus(second) is None  # the focused take turns
    assert fixer.held_for_focus(cfg) is None  # their queues have nothing: the others go on
    work.begin(fixer.QUEUE_WORK, second.name, queued=True)
    try:
        assert fixer.held_for_focus(cfg) == "local-portal"
        assert fixer.held_for_focus(first) is None
        assert fixer._job(cfg) in (True, None)  # nothing new starts here
        work.update(fixer.QUEUE_WORK, second.name, queued=False, what="finding", id=3)
        assert fixer.held_for_focus(cfg) == "local-portal"  # still working on one
        work.update(fixer.QUEUE_WORK, second.name, what=None, id=None)
        assert fixer.held_for_focus(cfg) is None
    finally:
        work.end(fixer.QUEUE_WORK, second.name)
    assert fixer.focus_on(cfg, False) == {"focus": ["bank-node-a-local", "local-portal"]}  # it was not focused
    assert fixer.focus_on(first, False) == {"focus": ["local-portal"]}
    assert fixer.focus_on(second, False) == {"focus": []}


def test_focus_on_a_service_focuses_on_all_its_instances(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(fixer, "start", lambda config: started.append(config.name))
    monkeypatch.setattr(fixer, "unavailable_reason", lambda config: None)
    local, production = replace(cfg, name="local", service="obp-api"), replace(cfg, name="apisandbox", service="obp-api")
    portal = replace(cfg, name="local-portal", service="portal")
    configs = [local, production, portal]
    fixer.focus_on(portal, True)
    assert fixer.focus_service(configs, "obp-api", True) == {"focus": ["local-portal", "local", "apisandbox"]}
    assert started == ["local-portal", "local", "apisandbox"]
    assert fixer.focus_service(configs, "obp-api", False) == {"focus": ["local-portal"]}
    with pytest.raises(ValueError):
        fixer.focus_service(configs, "nothing", True)
    fixer.focus_on(portal, False)


def test_one_fix_takes_every_finding_of_its_sonarcloud_rule_and_the_others_leave_the_queue(cfg, trees, monkeypatch):
    source, worktree = trees
    store = Store(cfg.db_path)
    made = {}
    for name, rule in (("A", "s:1"), ("B", "s:1"), ("C", "s:2")):
        made[name] = store.upsert_finding({
            "key": f"sonar:{name}", "title": f"Check this in {name}.scala", "category": "security", "signature_ids": [],
            "evidence": f"SonarCloud (Ada_OBP-API) reports, by its rule {rule}, security high:\n- {name}.scala:3 on the main branch",
            "hypothesis": "h", "files": [f"{name}.scala:3"], "suggested_fix": "f", "impact": 4, "confidence": 0.6,
            "effort": 1, "trend": "stable"})
    store.db.execute("UPDATE findings SET fix_status = 'queued' WHERE id = ?", (made["B"],))
    store.commit()
    store.close()
    asked = []
    run = claude_that(worktree, FIXED)
    monkeypatch.setattr(fixer, "run_claude", lambda *a, **k: (asked.append(a[0]), run(*a, **k))[1])
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    fixer.fix(cfg, made["A"])
    told = " ".join(map(str, asked[0]))
    assert f"#{made['B']} Check this in B.scala" in told and "C.scala" not in told  # the same rule only
    assert row(cfg, made["B"])["fix_status"] is None  # out of the queue: this fix takes it
