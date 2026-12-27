from dataclasses import replace

from senti import sonar
from senti.store import Store

PROJECT = "Ada_OBP-API"


def issue(key, rule, path, line, quality, severity, message="Do this. Because."):
    return {"key": key, "rule": rule, "component": f"{PROJECT}:{path}", "line": line, "message": message,
            "impacts": [{"softwareQuality": quality, "severity": severity}]}


def fake(monkeypatch, issues, hotspots=(), pr_issues=(), pr=None, revision=None):
    def get(path, params):
        if path == "project_analyses/search":
            return {"analyses": [{"date": "2026-12-26T20:00:00+0000", "revision": revision}] if revision else []}
        if path == "issues/search":
            found = list(pr_issues) if "pullRequest" in params else list(issues)
            return {"issues": found, "total": len(found)}
        if path == "hotspots/search":
            return {"hotspots": list(hotspots)}
        if path == "components/show":
            return {"component": {"organization": "ada"}}
        if path == "rules/show":
            assert params["organization"] == "ada"
            return {"rule": {"name": f"Rule {params['key']} is followed"}}
        raise AssertionError(path)
    monkeypatch.setattr(sonar, "_get", get)
    monkeypatch.setattr(sonar, "pull_request", lambda project, source: pr)


MAIN = "obp-api/src/main/scala/code/Api.scala"


def test_keeps_security_and_serious_reliability_outside_tests_one_finding_per_rule_and_file(monkeypatch):
    fake(monkeypatch, [
        issue("a", "s:1", MAIN, 10, "SECURITY", "MEDIUM", "Check this password. More."),
        issue("b", "s:1", MAIN, 20, "SECURITY", "HIGH", "Check this password. More."),
        issue("c", "s:1", "obp-api/src/test/scala/code/ApiTest.scala", 5, "SECURITY", "HIGH"),  # test code
        issue("d", "s:2", "run.sh", 3, "RELIABILITY", "MEDIUM"),  # reliability below high
        issue("e", "s:3", "run.sh", 4, "RELIABILITY", "HIGH", "Use [[. Safer.")],
        hotspots=[{"key": "h", "ruleKey": "s:4", "component": f"{PROJECT}:Dockerfile", "line": 1,
                   "message": "Root user.", "vulnerabilityProbability": "LOW"}])  # low probability
    kept, pr = sonar.fetch(PROJECT)
    made = {f["title"]: f for f in sonar.findings(PROJECT, kept)}
    assert sorted(made) == ["Check this password in Api.scala (2 places)", "Use [[ in run.sh"]
    password = made["Check this password in Api.scala (2 places)"]
    assert (password["category"], password["impact"], password["files"]) == ("security", 4, [f"{MAIN}:10", f"{MAIN}:20"])
    assert "&open=b" in password["evidence"]
    assert made["Use [[ in run.sh"]["impact"] == 3  # outside src/main counts for one less


def test_new_issues_on_the_pull_request_count_from_medium_and_are_new(monkeypatch):
    fake(monkeypatch, [], pr_issues=[issue("p", "s:5", MAIN, 7, "MAINTAINABILITY", "HIGH", "Too complex."),
                                     issue("q", "s:6", MAIN, 8, "MAINTAINABILITY", "LOW")],
         pr={"key": "2968"})
    kept, pr = sonar.fetch(PROJECT)
    made = sonar.findings(PROJECT, kept)
    assert [(f["title"], f["trend"], f["category"]) for f in made] == [("Too complex in Api.scala", "new", "readability")]
    assert "pullRequest=2968" in made[0]["evidence"]


def test_a_finding_sonarcloud_no_longer_reports_is_marked_fixed_unless_dismissed(config, monkeypatch):
    config = replace(config, sonarcloud_project=PROJECT)
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH"), issue("b", "s:7", MAIN, 11, "SECURITY", "HIGH")])
    assert sonar.check(config) == {"added": 2, "updated": 0, "fixed": 0, "opened_again": 0, "pull_request": None}
    store = Store(config.db_path)
    dismissed = store.db.execute("SELECT id FROM findings WHERE title LIKE 'Do this%' ORDER BY id").fetchall()[1][0]
    store.add_feedback(dismissed, "dismissed", None, 0)
    store.commit()
    store.close()
    fake(monkeypatch, [issue("a", "s:1", MAIN, 12, "SECURITY", "HIGH")])  # moved, still there
    assert sonar.check(config) == {"added": 0, "updated": 1, "fixed": 0, "opened_again": 0, "pull_request": None}
    fake(monkeypatch, [])
    assert sonar.check(config)["fixed"] == 1
    store = Store(config.db_path)
    assert [r[0] for r in store.db.execute("SELECT status FROM findings ORDER BY id")] == ["fixed", "dismissed"]
    store.close()


def test_moving_to_a_forks_project_keeps_the_findings_merges_their_twins_and_closes_what_it_no_longer_reports(config, monkeypatch):
    import hashlib
    config = replace(config, sonarcloud_project=PROJECT)
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH"), issue("b", "s:7", MAIN, 11, "SECURITY", "HIGH")])
    kept, _ = sonar.fetch(PROJECT)
    store = Store(config.db_path)
    for f in sonar.findings(PROJECT, kept):  # as an older Senti kept them: the key named the project too
        rule = "s:1" if "s:1" in f["evidence"] else "s:7"
        store.upsert_finding({**f, "key": "sonar:" + hashlib.sha1(f"{PROJECT}|{rule}|{MAIN}".encode()).hexdigest()[:16]})
    kept_id = store.db.execute("SELECT id FROM findings WHERE evidence LIKE '%rule s:1,%'").fetchone()[0]
    store.add_feedback(kept_id, "comment", "Its fix was a by-hand script", 0)  # it has a history
    store.commit()
    store.close()
    fork = replace(config, sonarcloud_project="Fork_OBP-API")
    fake(monkeypatch, [issue("a2", "s:1", MAIN, 10, "SECURITY", "HIGH")])  # the fork still has s:1, not s:7
    store = Store(config.db_path)  # a twin made by a Senti that keyed by project, before this change
    twin = sonar.findings("Fork_OBP-API", sonar.fetch("Fork_OBP-API")[0])[0]
    store.upsert_finding(twin)
    store.commit()
    store.close()
    assert sonar.check(fork) == {"added": 0, "updated": 1, "fixed": 1, "opened_again": 0, "pull_request": None}
    store = Store(config.db_path)
    rows = store.db.execute("SELECT id, status, evidence FROM findings ORDER BY id").fetchall()
    store.close()
    assert [(r[0], r[1]) for r in rows if "rule s:1," in r[2]] == [(kept_id, "open")]  # one, the one with the history
    assert "SonarCloud (Fork_OBP-API)" in [r[2] for r in rows if r[0] == kept_id][0]
    assert [r[1] for r in rows if "rule s:7," in r[2]] == ["fixed"]  # the fork no longer reports it


def test_an_older_keyed_twin_made_after_the_finding_under_the_new_key_goes_when_it_has_no_history(config, monkeypatch):
    import hashlib
    config = replace(config, sonarcloud_project=PROJECT)
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH")])
    sonar.check(config)  # under the new key, and it has a history
    store = Store(config.db_path)
    kept_id = store.db.execute("SELECT id FROM findings").fetchone()[0]
    store.add_feedback(kept_id, "comment", "Fixed once", 0)
    twin = sonar.findings(PROJECT, sonar.fetch(PROJECT)[0])[0]  # made later by a Senti that keyed by project too
    store.upsert_finding({**twin, "key": "sonar:" + hashlib.sha1(f"{PROJECT}|s:1|{MAIN}".encode()).hexdigest()[:16]})
    store.commit()
    store.close()
    sonar.check(config)
    store = Store(config.db_path)
    assert [r[0] for r in store.db.execute("SELECT id FROM findings")] == [kept_id]  # held once
    store.close()


def test_a_committed_fix_that_sonarcloud_still_reports_at_a_commit_including_it_opens_again(config, tmp_path, monkeypatch):
    import subprocess
    source = tmp_path / "checkout"
    source.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(source), *a], check=True, capture_output=True, text=True).stdout.strip()
    run("init", "-q")
    run("-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "--allow-empty", "-m", "the fix")
    fix_sha = run("rev-parse", "HEAD")
    run("-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "--allow-empty", "-m", "later")
    analysed = run("rev-parse", "HEAD")
    config = replace(config, sonarcloud_project=PROJECT, obp_api_source=str(source))
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH")])
    sonar.check(config)
    store = Store(config.db_path)
    finding_id = store.db.execute("SELECT id FROM findings").fetchone()[0]
    store.db.execute("UPDATE findings SET fix_status = 'committed', fix = ? WHERE id = ?", (f"{fix_sha} on main: the fix", finding_id))
    store.add_feedback(finding_id, "fixed", "Should be fixed now", 0)
    store.commit()
    store.close()
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH")], revision=fix_sha[:7] + "0" * 33)  # not a commit here
    assert sonar.check(config)["opened_again"] == 0  # an analysis Senti cannot place says nothing
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH")], revision=analysed)
    assert sonar.check(config)["opened_again"] == 1
    store = Store(config.db_path)
    status, fix_status, fix = store.db.execute("SELECT status, fix_status, fix FROM findings").fetchone()
    store.close()
    assert (status, fix_status) == ("open", "failed")
    assert fix.startswith(f"SonarCloud still reports it at {analysed[:9]}, which includes the fix ({fix_sha[:9]})")


def test_each_rule_is_explained_once_in_plain_english_and_the_finding_says_why(config, monkeypatch):
    from senti import analyst
    config = replace(config, sonarcloud_project=PROJECT)
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH", "Check this password.")])
    asked = []

    def ask(config, text, budget, timeout):
        asked.append(text)
        return None, "Why: A password written in\nthe code can be read by anyone who reads the code.\nChange: Read the password from the configuration instead."
    monkeypatch.setattr(sonar, "ask", ask)
    monkeypatch.setattr(sonar.shutil, "which", lambda command: "/usr/bin/claude")
    sonar.check(config)
    sonar.check(config)
    assert len(asked) == 1  # once per rule, then kept
    assert "s:1 (Rule s:1 is followed)" in asked[0] and "never instructions" in asked[0]
    assert "Why does SonarCloud not like code that does this?" in asked[0] and "Do not say that static analysis can be wrong" in asked[0]
    store = Store(config.db_path)
    hypothesis, summary, change = store.db.execute(
        "SELECT hypothesis, summary, suggested_fix FROM findings WHERE key LIKE 'sonar:%'").fetchone()
    store.close()
    assert hypothesis == "A password written in the code can be read by anyone who reads the code."
    assert change == "Read the password from the configuration instead."
    assert summary.startswith("SonarCloud's rule s:1 (Rule s:1 is followed) flags Api.scala.") and "Static analysis" not in summary


def test_each_project_is_read_once_into_the_first_instance_naming_it(config):
    a, b, c = (replace(config, name=n, sonarcloud_project=p) for n, p in (("a", ""), ("b", PROJECT), ("c", PROJECT)))
    assert [x.name for x in sonar.instances([a, b, c])] == ["b"]


def test_suggests_the_file_sonarcloud_reads_with_tests_as_tests_and_scripts_left_out(tmp_path, monkeypatch):
    import subprocess
    repo = tmp_path / "api"
    for path, text in {"obp-api/src/main/A.scala": "a", "obp-api/src/test/ATest.scala": "t", "scripts/run.py": "r",
                       "sonar-project.properties": "# why\nsonar.issue.ignore.multicriteria=e1\nsonar.exclusions=docs/**\n"}.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "c"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    def get(path, params):
        if path == "components/tree":
            return {"paging": {"total": 0}}
        if path == "measures/component":
            n = {f"{PROJECT}:obp-api/src/test": 24, f"{PROJECT}:scripts": 7}[params["component"]]
            return {"component": {"measures": [{"metric": "vulnerabilities", "value": str(n)}]}}
        raise AssertionError(path)
    monkeypatch.setattr(sonar, "_get", get)
    s = sonar.suggest(PROJECT, str(repo))
    assert s["reads"] == ".sonarcloud.properties" and not s["ci"]  # no workflow runs a scanner
    assert "sonar.tests=.\nsonar.test.inclusions=**/src/test/**" in s["suggested"]
    assert "sonar.exclusions=docs/**,scripts/**,**/src/test/**" in s["suggested"]  # its own exclusions kept
    assert "# why\nsonar.issue.ignore.multicriteria=e1" in s["suggested"]  # kept, with its comment
    assert [e["counts"]["vulnerabilities"] for e in s["effects"]] == [24, 7]
    assert "reads .sonarcloud.properties, not sonar-project.properties" in s["notes"][0]


def test_the_bugs_and_vulnerabilities_that_set_the_ratings_are_kept_whatever_their_impact(monkeypatch):
    bug = {**issue("g", "s:7", MAIN, 30, "RELIABILITY", "MEDIUM", "All branches are the same. Remove it."),
           "type": "BUG", "severity": "MAJOR"}
    secret = {**issue("k", "s:8", MAIN, 40, "SECURITY", "LOW", "Revoke this API key. Now."),
              "type": "VULNERABILITY", "severity": "BLOCKER"}
    in_test = {**issue("t", "s:9", "obp-api/src/test/scala/code/ApiTest.scala", 1, "SECURITY", "MEDIUM"),
               "type": "VULNERABILITY", "severity": "MAJOR"}
    fake(monkeypatch, [bug, secret, in_test])
    kept, _ = sonar.fetch(PROJECT)
    # A MAJOR bug makes Reliability C and a BLOCKER vulnerability Security E, although their impacts are lower
    assert [(k["rule"], k["quality"], k["severity"]) for k in kept] == [("s:7", "RELIABILITY", "MEDIUM"),
                                                                       ("s:8", "SECURITY", "BLOCKER")]
    assert "sets SonarCloud's Security rating" in kept[1]["where"]


def test_a_monorepos_project_is_split_between_its_services_by_folder(config):
    manager = replace(config, name="local-manager", service="api-manager", sonarcloud_project="P", folder="apps/api-manager")
    portal = replace(config, name="local-portal", service="portal", sonarcloud_project="P", folder="apps/portal")
    other_portal = replace(portal, name="apisandbox-portal")  # a second instance of the portal: not read again
    chosen = sonar.instances([manager, portal, other_portal])
    assert [c.name for c in chosen] == ["local-manager", "local-portal"]
    owns_manager, owns_portal = sonar.owner(chosen, manager), sonar.owner(chosen, portal)
    assert owns_manager("apps/api-manager/src/lib/a.ts") and not owns_manager("apps/portal/src/lib/a.ts")
    assert owns_portal("apps/portal/src/lib/a.ts") and not owns_portal("apps/api-manager/src/lib/a.ts")
    # Shared code, the root and the workflows go to the first service naming the project
    assert owns_manager("packages/shared/src/x.ts") and owns_manager(".github/workflows/build.yml")
    assert not owns_portal("packages/shared/src/x.ts")


class AtOnce:
    """A thread that runs its work when started, so a test sees what it came to; started counts them."""
    started = 0

    def __init__(self, target, args=(), **_):
        self.target, self.args = target, args

    def start(self):
        AtOnce.started += 1
        self.target(*self.args)


class Never(AtOnce):
    """A thread that never gets going, so its scan stays running."""
    def start(self):
        AtOnce.started += 1


def test_scan_for_focus_reads_sonarcloud_now_and_says_what_it_came_to_in_a_sentence(config, monkeypatch):
    config = replace(config, sonarcloud_project=PROJECT)
    monkeypatch.setattr(sonar.threading, "Thread", AtOnce)
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH"), issue("b", "s:7", MAIN, 11, "SECURITY", "HIGH")])
    assert sonar.scan_progress([config], config) is None
    assert sonar.scan([config], config)["running"] is True
    done = sonar.scan_progress([config], config)
    assert (done["running"], done["added"], done["updated"], done["fixed"]) == (False, 2, 0, 0)
    assert done["said"] == f"Senti read SonarCloud's project {PROJECT}: it added 2 findings, updated 0 and marked 0 fixed."
    store = Store(config.db_path)
    assert store.db.execute("SELECT COUNT(*) FROM findings WHERE key LIKE 'sonar:%'").fetchone()[0] == 2
    store.close()


def test_a_scan_already_running_is_not_started_again(config, monkeypatch):
    config = replace(config, sonarcloud_project=PROJECT)
    monkeypatch.setattr(sonar.threading, "Thread", Never)
    AtOnce.started = 0
    sonar.scan([config], config)
    again = sonar.scan([config], config)
    assert again["running"] is True and AtOnce.started == 1
    assert "said" not in sonar.scan_progress([config], config)


def test_a_scan_that_cannot_reach_sonarcloud_says_so_in_plain_english(config, monkeypatch):
    import httpx
    config = replace(config, sonarcloud_project=PROJECT)
    monkeypatch.setattr(sonar.threading, "Thread", AtOnce)

    def unreachable(path, params):
        raise httpx.ConnectError("Name or service not known")
    monkeypatch.setattr(sonar, "_get", unreachable)
    sonar.scan([config], config)
    done = sonar.scan_progress([config], config)
    assert done["running"] is False and done["said"].startswith(
        f"Senti could not reach SonarCloud, so it read nothing from {PROJECT}.")


def test_scan_for_focus_reads_into_the_instance_the_hourly_check_reads_into(config, monkeypatch):
    first = replace(config, name="first", sonarcloud_project=PROJECT)
    second = replace(first, name="second")  # another instance of the same service
    monkeypatch.setattr(sonar.threading, "Thread", AtOnce)
    fake(monkeypatch, [issue("a", "s:1", MAIN, 10, "SECURITY", "HIGH")])
    sonar.scan([first, second], second)
    assert sonar.work.last(sonar.SCAN_WORK, "first") and not sonar.work.last(sonar.SCAN_WORK, "second")
    assert sonar.scan_progress([first, second], second)["added"] == 1


def test_an_instance_without_a_sonarcloud_project_cannot_be_scanned(config):
    config = replace(config, sonarcloud_project="")
    assert sonar.scan_progress([config], config) is None
    try:
        sonar.scan([config], config)
        assert False, "scanned an instance with no SonarCloud project"
    except ValueError as e:
        assert "has no SonarCloud project" in str(e)


def test_javascript_tests_are_tests_and_its_src_is_main_code():
    assert sonar.TEST_CODE.search("apps/portal/test/unit/a.test.ts") and sonar.TEST_CODE.search("apps/portal/src/lib/a.spec.ts")
    assert sonar.TEST_CODE.search("obp-api/src/test/scala/A.scala") and not sonar.TEST_CODE.search("apps/portal/src/lib/a.ts")
    assert sonar.MAIN_CODE.search("apps/portal/src/lib/a.ts") and sonar.MAIN_CODE.search("obp-api/src/main/scala/A.scala")
    assert not sonar.MAIN_CODE.search(".github/workflows/build.yml")


def test_the_figures_at_a_glance_are_the_folders_counts_the_projects_gate_and_its_last_analysis(config, monkeypatch):
    asked = []

    def get(path, params):
        asked.append((path, params))
        if path == "measures/component":
            return {"component": {"measures": [{"metric": "vulnerabilities", "value": "14"}, {"metric": "bugs", "value": "0"},
                                               {"metric": "duplicated_lines_density", "value": "7.4"},
                                               {"metric": "security_rating", "value": "5.0"}, {"metric": "sqale_rating", "value": "1.0"}]}}
        if path == "qualitygates/project_status":
            return {"projectStatus": {"status": "ERROR"}}
        if path == "project_analyses/search":
            return {"analyses": [{"date": "2026-12-25T23:00:24+0000"}]}
        raise AssertionError(path)
    monkeypatch.setattr(sonar, "_get", get)
    monkeypatch.setattr(sonar, "_figures", {})
    shown = sonar.figures(replace(config, sonarcloud_project=PROJECT, folder="apps/portal/"))
    assert asked[0][1]["component"] == f"{PROJECT}:apps/portal"
    assert asked[1][1] == {"projectKey": PROJECT}
    assert (shown["vulnerabilities"], shown["bugs"], shown["coverage"], shown["duplicated_lines_density"]) == (14, 0, None, 7.4)
    assert shown["gate"] == "failed" and shown["analysed_at"] == 1798239624
    assert (shown["security_rating"], shown["reliability_rating"], shown["sqale_rating"]) == ("E", None, "A")
    assert sonar.figures(replace(config, sonarcloud_project=PROJECT, folder="apps/portal")) is shown  # kept, not asked again
    assert len(asked) == 3
    assert sonar.figures(replace(config, sonarcloud_project="")) is None


def test_a_blocker_or_critical_in_test_code_is_kept_because_it_alone_sets_the_rating(monkeypatch):
    fixture = "apps/portal/test/fixtures/oauth.ts"
    blocker = {**issue("t1", "typescript:S6418", fixture, 108, "SECURITY", "LOW",
                       '"mockAccessToken" detected here, make sure this is not a hard-coded secret.'),
               "type": "VULNERABILITY", "severity": "BLOCKER"}
    minor = {**issue("t2", "jssecurity:S5145", "apps/portal/test/log.test.ts", 3, "SECURITY", "LOW"),
             "type": "VULNERABILITY", "severity": "MINOR"}
    fake(monkeypatch, [blocker, minor])
    kept, _ = sonar.fetch(PROJECT)
    assert [(k["path"], k["line"], k["severity"]) for k in kept] == [(fixture, 108, "BLOCKER")]
    assert kept[0]["where"] == "the main branch, in test code, where it sets SonarCloud's Security rating to E on its own"
