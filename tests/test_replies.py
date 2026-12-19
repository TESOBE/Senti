import json

from senti import fixer, recheck, replies
from senti.store import Store
from test_fixer import FIXED, claude_that, new_finding, row, cfg, trees  # noqa: F401 (fixtures)


def comment(cfg, fid, text):
    store = Store(cfg.db_path)
    store.add_feedback(fid, "comment", text, 7)
    store.commit()
    store.close()


def test_the_reply_and_the_action_are_read_from_the_answer():
    assert replies.parse("Reply: It is a dev script.\nNobody reaches it.\nAction: dismissed") == \
        ("It is a dev script.\nNobody reaches it.", "dismissed")
    assert replies.parse("Reply: Yes.\nAction: delete everything") == ("Yes.", "none")  # not an action Senti has
    assert replies.parse(None) == (None, "none")


def test_answers_the_latest_comment_with_the_earlier_ones_as_context_and_acts_on_it(cfg, monkeypatch):
    fid = new_finding(cfg)
    comment(cfg, fid, "Is this reachable?")
    comment(cfg, fid, "It is a developer script, please dismiss it")
    seen = []
    monkeypatch.setattr(replies, "run_claude", lambda cmd, *a: seen.append(cmd[2]) or (
        None, 0.2, "Reply: Agreed: only developers run it by hand.\nAction: dismissed", None))
    assert replies.answer(cfg, fid) == "Agreed: only developers run it by hand."
    assert "- Is this reachable?" in seen[0] and "The comment to answer:\nIt is a developer script" in seen[0]
    f = row(cfg, fid)
    assert f["status"] == "dismissed" and f["reply_status"] == "done"
    assert f["reply"] == "Agreed: only developers run it by hand.\n\nDismissed it."
    assert f["reply_to"] == "It is a developer script, please dismiss it"
    store = Store(cfg.db_path)
    assert store.db.execute("SELECT from_sentinel FROM feedback WHERE verdict = 'dismissed'").fetchone()[0] == 0  # the person asked



def test_a_comment_on_a_feature_request_is_answered_but_never_acted_on(cfg, monkeypatch):
    from senti import wanted
    number = wanted.add(cfg, "Add a load test for OBP-API")
    comment(cfg, number, "Could OBP-Load-Tester do this? If so, dismiss the request")
    seen = []
    monkeypatch.setattr(replies, "run_claude", lambda cmd, *a: seen.append(cmd[2]) or (
        None, 0.2, "Reply: It could: it already sends load to OBP-API.\nAction: dismissed", None))
    assert replies.answer(cfg, number) == "It could: it already sends load to OBP-API."
    assert "The feature request:\nAdd a load test for OBP-API" in seen[0] and "you take no action" in seen[0]
    f = row(cfg, number)
    assert f["reply"] == "It could: it already sends load to OBP-API." and f["status"] != "dismissed"  # no action


def test_each_answer_is_kept_with_the_comment_it_answers(cfg, monkeypatch):
    fid = new_finding(cfg)
    answers = iter(["Reply: Yes, from the payments page.", "Reply: Commit abc123 made it."])
    monkeypatch.setattr(replies, "run_claude", lambda cmd, *a: (None, 0.1, next(answers), None))
    comment(cfg, fid, "Is this reachable?")
    replies.answer(cfg, fid)
    comment(cfg, fid, "Which commit made it?")
    replies.answer(cfg, fid)
    comment(cfg, fid, "Thanks")  # not answered yet
    store = Store(cfg.db_path)
    try:
        assert fixer.exchanges_of(store, fid) == [
            {"comment": "Is this reachable?", "reply": "Yes, from the payments page."},
            {"comment": "Which commit made it?", "reply": "Commit abc123 made it."},
            {"comment": "Thanks", "reply": None}]
    finally:
        store.close()


def test_fix_again_takes_a_staged_fix_back_out_and_queues_it(cfg, trees, monkeypatch):
    source, worktree = trees
    fid = new_finding(cfg)
    monkeypatch.setattr(fixer, "run_claude", claude_that(worktree, FIXED))
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    assert fixer.fix(cfg, fid) == "staged"
    monkeypatch.setattr(fixer, "start", lambda config: None)  # the queue is not worked through here
    said = replies.act(cfg, fid, "fix again without tests")
    assert said.startswith("Took the staged fix back out of your working tree and queued it for Fix this without tests")
    f = row(cfg, fid)
    assert f["fix_status"] == "queued" and f["fix_tests"] == 0
    assert (source / "obp-api/src/A.scala").read_text() == "broken\n"


def test_a_failed_answer_says_so_and_does_nothing(cfg):
    fid = new_finding(cfg)
    comment(cfg, fid, "Dismiss it")
    assert replies.answer(cfg, fid) is None  # conftest: Claude Code is not run in tests
    f = row(cfg, fid)
    assert f["reply_status"] == "failed" and f["reply"].startswith("Could not answer") and f["status"] == "open"
