import subprocess
from dataclasses import replace

from senti import recheck, work
from senti.store import RUNNING_SECONDS, Store, now
from test_history import git, make_repo


def finding(store, files=("A.scala:2",), signature_ids=(), key="k"):
    fid = store.upsert_finding({"key": key, "title": "t", "category": "bug", "signature_ids": list(signature_ids),
                                "evidence": "e", "hypothesis": "h", "files": list(files), "suggested_fix": "f",
                                "impact": 1, "confidence": 0.5, "effort": 1, "trend": "new"})
    store.commit()
    return fid


def test_changes_since_lists_the_commits_that_changed_the_findings_files(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "A.scala").write_text("one\nfixed\nthree\n")
    git(repo, "commit", "-qam", "fix two")
    changes = recheck.changes_since(str(repo), "HEAD~2", "HEAD", ["A.scala:2", "not a ref"])
    assert len(changes) == 1 and changes[0].endswith("fix two")
    assert recheck.changes_since(str(repo), "HEAD", "HEAD", ["A.scala:2"]) == []


def test_look_again_reads_the_running_commit_and_starts_in_the_background(config, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    cfg = replace(config, obp_api_source=str(repo))
    store = Store(cfg.db_path)
    fid = finding(store, signature_ids=["sig1"])
    store.db.execute("INSERT INTO deployments (git_commit, first_seen, last_seen) VALUES ('notinthecheckout', 1, strftime('%s','now'))")
    store.commit()
    store.close()
    started = []
    monkeypatch.setattr(recheck.threading, "Thread",
                        lambda target, args, **kw: type("T", (), {"start": lambda self: started.append(args)})())
    answer = recheck.recheck(cfg, fid)
    assert answer["recheck_status"] == "running" and answer["recheck_progress"]["steps"] == 0
    assert recheck.progress(cfg.name, fid)["step"].startswith("Reading")  # shown on the page while it looks
    work.end(recheck.LOOK_WORK, cfg.name, fid)
    text = started[0][2]
    assert "not in the checkout, so read the checkout's HEAD" in text
    assert "sig1: 0 times" in text and "Still an issue at" in text
    store = Store(cfg.db_path)
    assert store.db.execute("SELECT recheck_status FROM findings WHERE id = ?", (fid,)).fetchone()[0] == "running"


def test_the_answer_is_kept_with_the_finding(config, monkeypatch):
    store = Store(config.db_path)
    fid = finding(store)
    store.close()
    monkeypatch.setattr(recheck, "run_claude", lambda *a: (None, 0.1, "Fixed at abc by abc (2026-10-11, Ada): it checks.", None))
    recheck._look(config, fid, "prompt")
    store = Store(config.db_path)
    row = store.db.execute("SELECT recheck, recheck_status, rechecked_at FROM findings WHERE id = ?", (fid,)).fetchone()
    assert row["recheck"].startswith("Fixed at abc") and row["recheck_status"] == "done" and row["rechecked_at"] <= now()


def test_looking_again_at_the_security_findings_to_review_moves_the_fixed_ones_to_done(config, monkeypatch):
    store = Store(config.db_path)
    ids = {}
    for key, category, status in [("fixed", "security", "suggested"), ("still", "security", "suggested"),
                                  ("open", "security", "open"), ("bug", "bug", "suggested")]:
        ids[key] = store.upsert_finding({"key": key, "title": key, "category": category, "signature_ids": [],
                                         "evidence": "e", "hypothesis": "h", "files": [], "suggested_fix": "f",
                                         "impact": 1, "confidence": 0.5, "effort": 1, "trend": "new"})
        store.db.execute("UPDATE findings SET status = ? WHERE id = ?", (status, ids[key]))
    store.commit()
    store.close()
    looked = []
    monkeypatch.setattr(recheck, "_start", lambda cfg, fid: (f"prompt {fid}", None))
    monkeypatch.setattr(recheck, "_look", lambda cfg, fid, text: looked.append(fid) or (
        "Fixed at abc by abc (2026-10-12, Ada): it checks." if fid == ids["fixed"] else "Still an issue at abc: no check."))
    monkeypatch.setattr(recheck.threading, "Thread",
                        lambda target, args, **kw: type("T", (), {"start": lambda self: target(*args)})())
    assert recheck.sweep(config)["total"] == 2
    assert sorted(looked) == sorted([ids["fixed"], ids["still"]])  # only security findings to review
    shown = recheck.sweep_progress(config.name)
    assert shown["running"] is False and shown["done"] == 2 and shown["fixed"] == 1
    store = Store(config.db_path)
    status = dict(store.db.execute("SELECT key, status FROM findings").fetchall())
    assert status == {"fixed": "fixed", "still": "suggested", "open": "open", "bug": "suggested"}
    comment = store.db.execute("SELECT comment FROM feedback WHERE finding_id = ?", (ids["fixed"],)).fetchone()[0]
    assert comment.startswith("Look again: Fixed at abc")


def test_look_again_on_one_finding_moves_it_to_done_when_fixed_but_not_a_dismissed_one(config, monkeypatch):
    store = Store(config.db_path)
    fixed, dismissed, still = finding(store), finding(store, key="d"), finding(store, key="s")
    store.db.execute("UPDATE findings SET status = 'suggested' WHERE id IN (?, ?)", (fixed, still))
    store.db.execute("UPDATE findings SET status = 'dismissed' WHERE id = ?", (dismissed,))
    store.commit()
    store.close()
    monkeypatch.setattr(recheck, "run_claude", lambda cmd, *a: (None, 0.1, (
        "Still an issue at abc: no check." if f"prompt {still}" in cmd else "Fixed at abc by abc (2026-10-11, Ada): it checks."), None))
    monkeypatch.setattr(recheck, "command", lambda cfg, text: text)
    assert recheck._look_and_mark(config, fixed, f"prompt {fixed}") is True
    assert recheck._look_and_mark(config, dismissed, f"prompt {dismissed}") is False
    assert recheck._look_and_mark(config, still, f"prompt {still}") is False
    store = Store(config.db_path)
    status = {r[0]: r[1] for r in store.db.execute("SELECT id, status FROM findings")}
    assert status == {fixed: "fixed", dismissed: "dismissed", still: "suggested"}


def test_look_again_reads_the_checkout_when_the_instance_is_not_running(config, tmp_path):
    repo = make_repo(tmp_path)
    store = Store(config.db_path)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    store.db.execute("INSERT INTO deployments (git_commit, first_seen, last_seen) VALUES (?, 1, ?)",
                     (head, now() - RUNNING_SECONDS - 60))
    store.commit()
    commit, why = recheck.what_runs(store, str(repo))
    assert commit == "HEAD" and "has not answered since" in why  # what it ran last says nothing about now
    store.db.execute("UPDATE deployments SET last_seen = ?", (now(),))
    assert recheck.what_runs(store, str(repo)) == (head, f"The instance runs {head} now.")
    store.close()


def test_a_fix_committed_after_the_running_commit_is_told_apart(tmp_path):
    text = recheck.prompt({"title": "t", "evidence": "e", "hypothesis": "h", "files": '["A.scala:2"]', "suggested_fix": "f"},
                          "/src", "aaa", "bbbbbbbbbbbb", [], {}, "The instance runs bbbbbbbbbbbb now.",
                          ["c1 2026-12-07 Simon: fix two"])
    assert "c1 2026-12-07 Simon: fix two" in text and "The instance still runs bbbbbbbbb, from before that change" in text


def test_the_page_never_says_an_instance_that_does_not_answer_runs_a_commit(config):
    from senti import web
    store = Store(config.db_path)
    store.record_deployment("a" * 40)
    assert web.running_commit(store, config)["running"] is True
    store.db.execute("UPDATE deployments SET last_seen = ?", (now() - RUNNING_SECONDS - 60,))
    shown = web.running_commit(store, config)
    assert shown["running"] is False and shown["last_seen"] and store.running_deployment() is None
    store.close()


def test_a_fix_senti_knows_of_that_the_instance_does_not_run_yet_is_spelt_out_without_asking_claude(config, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    cfg = replace(config, obp_api_source=str(repo))
    rev = lambda ref: subprocess.run(["git", "-C", str(repo), "rev-parse", ref], capture_output=True, text=True).stdout.strip()
    running = rev("HEAD")
    (repo / "A.scala").write_text("one\nfixed\nthree\n")
    git(repo, "commit", "-qam", "Check the view", author="Simon <s@example.com>")
    fixing = rev("HEAD")[:9]
    store = Store(cfg.db_path)
    fid = finding(store)
    store.db.execute("UPDATE findings SET fix_status = 'skipped', fix = ? WHERE id = ?",
                     (f"Already fixed: by {fixing} (2026-12-07, Simon): it checks the view.", fid))
    store.db.execute("INSERT INTO deployments (git_commit, first_seen, last_seen) VALUES (?, 1, strftime('%s','now'))", (running,))
    store.commit()
    store.close()
    monkeypatch.setattr(recheck, "run_claude", lambda *a: (_ for _ in ()).throw(AssertionError("Claude is not asked")))
    answer = recheck.recheck(cfg, fid)
    assert answer["recheck_status"] == "done" and not recheck.is_running(cfg.name, fid)
    assert answer["recheck"].startswith(f"Fixed at {fixing} by {fixing} (")
    assert "Simon): Check the view. The instance still runs " + running[:9] in answer["recheck"]
    store = Store(cfg.db_path)
    row = store.db.execute("SELECT recheck, recheck_status, status FROM findings WHERE id = ?", (fid,)).fetchone()
    assert row["recheck"] == answer["recheck"] and row["recheck_status"] == "done" and row["status"] == "fixed"
    # Once the instance runs the fix, Claude is asked again, as for any other finding
    store.db.execute("UPDATE deployments SET git_commit = ?", (rev("HEAD"),))
    store.commit()
    assert recheck.fixed_after_running(dict(store.db.execute("SELECT * FROM findings WHERE id = ?", (fid,)).fetchone()),
                                       str(repo), rev("HEAD")) is None
    store.close()
