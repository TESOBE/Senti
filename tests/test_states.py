"""Recheck states: the findings and fixes against the checkout, without Claude."""

import os
import subprocess
from dataclasses import replace

from senti import states
from senti.store import Store


def commit(repo, message, when):
    dated = {**os.environ, "GIT_AUTHOR_DATE": f"{when} +0000", "GIT_COMMITTER_DATE": f"{when} +0000"}
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", message],
                   check=True, capture_output=True, env=dated)


def finding(store, key, **fix):
    store.upsert_finding({"key": key, "title": f"Problem {key}", "category": "bug", "signature_ids": [], "evidence": "e",
                          "hypothesis": "h", "files": ["log.ts:1"], "suggested_fix": "f", "impact": 3, "confidence": 0.8,
                          "effort": 1, "trend": "stable"})
    number = store.db.execute("SELECT id FROM findings WHERE key = ?", (key,)).fetchone()[0]
    store.db.execute("UPDATE findings SET fix_status = 'discarded', fix = 'Fixed: one line per event', fix_at = ?, "
                     "fix_files = '[\"log.ts\"]', fix_by_hand = ? WHERE id = ?", (fix["at"], fix.get("by_hand"), number))
    return number


def test_a_by_hand_fix_run_and_committed_outside_senti_is_put_right_and_a_reverted_one_is_left(config, tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "log.ts").write_text("as it was\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    commit(repo, "start", 1_700_000_000)
    config = replace(config, obp_api_source=str(repo), sonarcloud_project="")
    store = Store(config.db_path)
    by_hand = finding(store, "a", at=1_800_000_000, by_hand="#!/usr/bin/env bash\nsed -i ... log.ts\n")
    reverted = finding(store, "b", at=1_800_000_000)  # an ordinary fix the person reverted for real
    store.commit()
    store.close()
    assert states.recheck([config], config)["changed"] == []  # the script has not been run yet
    (repo / "log.ts").write_text("one line per event\n")  # the person runs the script and commits
    commit(repo, "Keep each log event on one line", 1_800_000_100)
    done = states.recheck([config], config)
    assert len(done["changed"]) == 1 and done["changed"][0].startswith(f"#{by_hand} (Problem a): its by-hand script was run")
    assert "“Keep each log event on one line”" in done["changed"][0] and done["sonarcloud"] is None
    store = Store(config.db_path)
    rows = {r[0]: (r[1], r[2], r[3]) for r in store.db.execute("SELECT id, fix_status, status, fix_message FROM findings")}
    store.close()
    assert rows[by_hand] == ("committed", "fixed", "Keep each log event on one line")
    assert rows[reverted][0] == "discarded"
    assert states.recheck([config], config)["summary"] == "Every fix was already recorded as it is in the checkout."
