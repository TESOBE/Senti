import json
from dataclasses import replace
import os
import subprocess

import pytest

from senti import fixer, resilience, wanted
from senti.store import Store, now
from test_fixer import cfg, trees  # noqa: F401 (fixtures)
from test_goals import made_requests
from test_history import git

CAUGHT = ("Convention: Request headers are read through the shared helper\n"
          "Mistake: Read the User-Agent header by hand in AbacCel.scala.\nFiles: obp-api/src/A.scala\n"
          "Caught: yes: HeaderLookupConventionsTest failed, naming AbacCel.scala")
MISSED = CAUGHT.replace("Caught: yes: HeaderLookupConventionsTest failed, naming AbacCel.scala",
                        "Caught: no: HeaderLookupConventionsTest and AbacCelTest passed")


def finding(store, key, files=(), created_at=None):
    finding_id = store.upsert_finding({"key": key, "title": "t", "category": "bug", "signature_ids": [], "evidence": "e",
                                       "hypothesis": "h", "files": list(files), "suggested_fix": "f", "impact": 1,
                                       "confidence": 0.5, "effort": 1, "trend": "new"})
    if created_at:
        store.db.execute("UPDATE findings SET created_at = ? WHERE id = ?", (created_at, finding_id))
    store.commit()
    return finding_id


def prober(worktree, monkeypatch, answer, planned=None):
    """Claude, probing: it changes A.scala in the worktree and answers `answer`."""
    def run(cmd, *args, **kwargs):
        (worktree / "obp-api/src/A.scala").write_text("careless\n")
        return None, 0.7, answer, None
    monkeypatch.setattr(resilience, "run_claude", run)
    monkeypatch.setattr(fixer, "compiles", lambda w, t: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    if planned is not None:  # the feature requests added, by number
        add = wanted.add
        monkeypatch.setattr(wanted, "add", lambda *a, **k: (lambda wanted_id: planned.append(wanted_id) or wanted_id)(add(*a, **k)))


def probes(cfg):
    store = Store(cfg.db_path)
    try:
        return [dict(r) for r in store.db.execute("SELECT * FROM probes ORDER BY id")]
    finally:
        store.close()


def test_the_score_is_the_weighted_mean_of_the_inputs_measured():
    assert resilience.combine({"probes": {"score": 50}, "sonar": {"score": 100}, "history": {"score": None},
                               "cryptography": {"score": None}}) == round((35 * 50 + 20 * 100) / 55)
    assert resilience.combine({"probes": {"score": None, "why": "too few"}}) is None


def test_sonarcloud_ratings_and_duplication_are_scored_and_its_coverage_is_an_input_of_its_own():
    part = resilience.sonar_part({"reliability_rating": 1.0, "security_rating": 5.0, "duplicated_lines_density": 4.0,
                                  "coverage": 60.0})
    assert part["score"] == round((100 + 0 + 80) / 3)
    assert "Test coverage" not in {i["name"] for i in part["items"]}
    items = {i["name"]: i for i in part["items"]}
    assert items["Security rating"]["value"] == "E, on SonarCloud's scale from A (best) to E (worst)."
    assert resilience.sonar_part({})["score"] is None


def test_each_issue_noted_offers_a_request_to_address_it():
    part = resilience.sonar_part({"reliability_rating": 1.0, "security_rating": 3.0, "duplicated_lines_density": 2.0,
                                  "coverage": 60.0})
    issues = {i["name"]: i.get("issue") for i in part["items"]}
    assert issues["Reliability rating"] is None and issues["Duplicated lines"] is None  # A, and within the gate
    assert issues["Security rating"]["kind"] == "goal" and "from C to A" in issues["Security rating"]["text"]
    coverage = resilience.coverage_part(None, None, 60.0)["items"][0]
    assert "from 60 % to 80 %" in coverage["issue"]["text"] and coverage["issue"]["kind"] == "goal"
    long = resilience.issue("cryptography:x:" + ",".join(f"src/F{n}.scala:1" for n in range(50)), "wanted", "t")
    assert len(long["key"]) <= 120 and long["key"] != resilience.issue(long["key"] + "1", "wanted", "t")["key"]


def test_weak_cryptography_in_the_code_is_listed_but_not_in_its_tests(tmp_path):
    repo = tmp_path / "svc"
    (repo / "src/main").mkdir(parents=True)
    (repo / "src/test").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "src/main/Crypto.scala").write_text('val c = Cipher.getInstance("AES/ECB/PKCS5Padding")\n')
    (repo / "src/test/CryptoTest.scala").write_text('MessageDigest.getInstance("MD5")\n')
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    part = resilience.cryptography_part(str(repo), "")
    names = [i["name"] for i in part["items"]]
    assert "ECB mode, or a cipher that defaults to it" in names and "MD5 or SHA-1" not in names
    assert part["items"][0]["places"] == ["src/main/Crypto.scala:1"]
    assert part["score"] == 100 - 20 - resilience.POST_QUANTUM_MISSING  # and the post-quantum key exchange is not seen
    (repo / "Cargo.toml").write_text('rustls = { features = ["prefer-post-quantum"] }\n')
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "post-quantum")
    assert resilience.cryptography_part(str(repo), "")["score"] == 80


def test_build_breaks_recurring_files_and_growing_allowlists_lower_the_history(config, tmp_path):
    repo = tmp_path / "svc"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "parity_allowlist.json").write_text("[]\n")
    git(repo, "add", ".")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "first"],
                   check=True, env={**os.environ, "GIT_COMMITTER_DATE": "2020-01-01T00:00:00"})
    (repo / "parity_allowlist.json").write_text("[\n" + "".join(f'"e{n}",\n' for n in range(10)) + "]\n")
    (repo / "allowlist_helper.py").write_text("print('a script, not a list')\n")  # not counted
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "ten more")
    store = Store(config.db_path)
    try:
        finding(store, "build:1")
        for n in range(3):
            finding(store, f"f{n}", files=["src/A.scala:10"])
        part = resilience.history_part(store, str(repo), "", now())
    finally:
        store.close()
    items = {i["name"]: i for i in part["items"]}
    assert items["Build breaks"]["value"] == ("The build broke once in the last 90 days, and stayed broken for less than "
                                              "an hour before it was fixed.")
    assert items["Files that keep producing findings"]["places"] == ["src/A.scala (3 findings)"]
    assert items["Allowlists"]["value"].startswith("11 lines were added to allowlists in the last 90 days.")  # 1 line, then 12
    assert part["score"] == round((90 + 90 + 98) / 3)  # 11 lines: 2 points
    assert resilience.allowlists(str(repo), "", now() - 90 * 86400)[0]["grew"] == 11
    (repo / "new_allowlist.txt").write_text("a\nb\nc\n")  # made inside the window: its first version is the baseline
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "a new list")
    (repo / "new_allowlist.txt").write_text("a\nb\nc\nd\n")
    git(repo, "commit", "-qam", "one more")
    assert {a["path"]: a["grew"] for a in resilience.allowlists(str(repo), "", now() - 90 * 86400)} == {
        "new_allowlist.txt": 1, "parity_allowlist.json": 11}


def test_a_probe_that_gets_through_is_thrown_away_and_becomes_one_feature_request(cfg, trees, monkeypatch):
    cfg = replace(cfg, suggest_guards=True)  # SENTINEL_SUGGEST_GUARDS=yes
    source, worktree = trees
    planned = []
    prober(worktree, monkeypatch, MISSED, planned)
    probe_id = resilience.queue_probe(cfg)["queued"]
    assert fixer._next_item(cfg) == ("probe", probe_id)  # after the findings and feature requests, of which there are none
    assert resilience.probe(cfg, probe_id) == "missed"
    assert (worktree / "obp-api/src/A.scala").read_text() == "broken\n"  # thrown away
    assert fixer.git(str(source), "status", "--porcelain") == ""  # never in the person's checkout
    done = probes(cfg)[0]
    assert done["convention"] == "Request headers are read through the shared helper" and done["git_commit"]
    assert json.loads(done["files"]) == ["obp-api/src/A.scala"] and done["wanted_id"] == planned[0]
    request = next(r for r in wanted.requests(cfg) if r["id"] == planned[0])
    assert "Read the User-Agent header by hand" in request["text"]
    # the same day, another miss adds no second request
    second = resilience.queue_probe(cfg)["queued"]
    assert resilience.probe(cfg, second) == "missed" and len(planned) == 1


def test_caught_probes_score_and_one_that_does_not_compile_is_not_counted(cfg, trees, monkeypatch):
    source, worktree = trees
    prober(worktree, monkeypatch, CAUGHT)
    for _ in range(3):
        assert resilience.probe(cfg, resilience.queue_probe(cfg)["queued"]) == "caught"
    monkeypatch.setattr(fixer, "compiles", lambda w, t: "error: not found")
    assert resilience.probe(cfg, resilience.queue_probe(cfg)["queued"]) == "invalid"
    store = Store(cfg.db_path)
    try:
        assert resilience.probes_part(store)["score"] == 100
    finally:
        store.close()
    measured = resilience.measure(cfg)
    assert measured["parts"]["probes"]["score"] == 100 and measured["parts"]["sonar"]["score"] is None
    resilience.measure(cfg)  # the same commit again: still one row
    view = resilience.view([cfg], cfg)
    assert len(view["trend"]) == 1 and view["latest"]["score"] == measured["score"]
    assert [p["status"] for p in view["probes"]] == ["invalid", "caught", "caught", "caught"]


def test_an_answer_without_its_lines_fails_the_probe_and_leaves_the_worktree_clean(cfg, trees, monkeypatch):
    source, worktree = trees
    prober(worktree, monkeypatch, "I looked around.")
    assert resilience.probe(cfg, resilience.queue_probe(cfg)["queued"]) == "failed"
    assert (worktree / "obp-api/src/A.scala").read_text() == "broken\n"


def test_probes_are_due_by_the_day_and_can_be_turned_off(cfg, monkeypatch):
    from dataclasses import replace
    monkeypatch.setattr(resilience, "claude_unavailable", lambda config, scheduled=False: None)
    monkeypatch.setattr(fixer, "start", lambda config: None)
    assert resilience.probe_due(cfg)
    resilience.queue_probe(cfg)
    assert not resilience.probe_due(cfg)
    assert resilience.queue_probe(cfg)["already"]
    assert resilience.probe_unavailable(replace(cfg, probes_per_day=0)) == "Senti runs no probes, because SENTINEL_PROBES_PER_DAY is 0 in .env"


def test_a_kind_of_bug_fixed_three_times_is_suggested_once(cfg, monkeypatch):
    cfg = replace(cfg, suggest_guards=True)  # SENTINEL_SUGGEST_GUARDS=yes
    planned = made_requests(monkeypatch)
    store = Store(cfg.db_path)
    for n in range(3):
        finding_id = finding(store, f"c{n}")
        store.db.execute("UPDATE findings SET status = 'fixed', bug_class = 'Missing or wrong Role check' WHERE id = ?",
                         (finding_id,))
    store.commit()
    store.close()
    assert resilience.suggest_for_recurring(cfg) == planned[0]
    assert resilience.suggest_for_recurring(cfg) is None
    assert "Missing or wrong Role check" in next(r for r in wanted.requests(cfg) if r["id"] == planned[0])["text"]


def test_address_this_makes_a_feature_request_or_an_observation_once_per_issue(cfg, trees, monkeypatch):
    cfg = replace(cfg, suggest_guards=True)  # SENTINEL_SUGGEST_GUARDS=yes
    source, worktree = trees
    planned = []
    prober(worktree, monkeypatch, MISSED, planned)
    for _ in range(2):  # the second miss of the day gets no feature request by itself
        assert resilience.probe(cfg, resilience.queue_probe(cfg)["queued"]) == "missed"
    store = Store(cfg.db_path)
    try:
        store.db.execute("INSERT INTO resilience (git_commit, ts, committed_at, score, parts) VALUES ('abc', 1, 1, 50, ?)",
                         (json.dumps({"sonar": resilience.sonar_part({"security_rating": 3.0})}),))
        store.commit()
    finally:
        store.close()
    shown = resilience.view([cfg], cfg)
    first, second = sorted(shown["probes"], key=lambda p: p["id"])
    assert first["wanted_id"] and "issue" not in first  # it links to its feature request instead
    assert second["issue"]["kind"] == "wanted" and second["issue"]["addressed"] is None
    made = resilience.address(cfg, second["issue"]["key"], "wanted", "Add a guard, as I wrote it")
    assert made == {"kind": "wanted", "id": planned[-1]} and len(planned) == 2
    assert next(r for r in wanted.requests(cfg) if r["id"] == made["id"])["text"] == "Add a guard, as I wrote it"
    rating = shown["latest"]["parts"][0]["items"][0]["issue"]
    noticed = resilience.address(cfg, rating["key"], "noticed", "Why is the security rating C?")
    assert noticed["kind"] == "noticed" and resilience.address(cfg, rating["key"], "wanted", "again")["already"]
    again = resilience.view([cfg], cfg)
    assert "issue" not in max(again["probes"], key=lambda p: p["id"])  # now it links to the feature request
    assert again["latest"]["parts"][0]["items"][0]["issue"]["addressed"] == {"kind": "noticed", "id": noticed["id"]}
    store = Store(cfg.db_path)
    try:
        assert [n["text"] for n in store.noticed()] == ["Why is the security rating C?"]
    finally:
        store.close()
    with pytest.raises(ValueError):
        resilience.address(cfg, "probe:9", "email", "text")


def test_a_guard_request_reads_as_paragraphs_and_old_ones_are_reworded():
    old = ("Add a guard that catches this careless mistake, which Senti's Resilience probe made and no test or check "
           "caught. The convention: Each management endpoint requires its own Role (deleting needs the delete Role, "
           "not the read Role). The mistake: In the Delete IP Penalty endpoint, I changed the Role. "
           "(in obp-api/src/A.scala, obp-api/src/B.scala). Prefer a test that checks the whole codebase for the "
           "convention (as a lint or a guard test does) over a test of one place, and a shared helper where the code "
           "repeats by hand what one should do. Keep any list of exceptions short, and say in it why each is allowed.")
    new = resilience.reword_old_guards("A step towards this goal for the service: " + old)
    assert new == "A step towards this goal for the service: " + resilience.guard_text(
        "Each management endpoint requires its own Role (deleting needs the delete Role, not the read Role)",
        "In the Delete IP Penalty endpoint, I changed the Role", ["obp-api/src/A.scala", "obp-api/src/B.scala"])
    assert "\n\nThe rule it broke: Each management endpoint" in new and "Where: obp-api/src/A.scala, obp-api/src/B.scala" in new
    assert resilience.reword_old_guards("Add a guard, as I wrote it") == "Add a guard, as I wrote it"


def test_no_guard_is_suggested_unless_senti_is_told_to(cfg, monkeypatch):
    planned = made_requests(monkeypatch)
    assert not cfg.suggest_guards  # SENTINEL_SUGGEST_GUARDS is off unless set
    assert resilience.suggest(cfg, "class:Path not checked", resilience.class_request("Path not checked", 4)) is None
    assert planned == []
