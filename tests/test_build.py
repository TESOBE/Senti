import subprocess
from dataclasses import replace

import httpx

from senti import build
from senti.store import Store

REPO = "ada/OBP-API"
API = "https://api.github.com/repos/ada/OBP-API/actions"


def run(id, name, conclusion="success", status="completed", sha="abcdef1234567", created="2026-10-19T10:00:00Z"):
    return {"id": id, "name": name, "status": status, "conclusion": conclusion, "head_sha": sha,
            "created_at": created, "html_url": f"https://github.com/ada/OBP-API/actions/runs/{id}"}


def fake(monkeypatch, runs, jobs=()):
    asked = []
    def get(url):
        asked.append(url)
        return {"jobs": list(jobs)} if "/jobs" in url else {"workflow_runs": runs}
    monkeypatch.setattr(build, "_get", get)
    return asked


def test_ok_when_the_latest_run_of_each_workflow_passed(monkeypatch):
    asked = fake(monkeypatch, [run(3, "Build", created="2026-10-19T11:00:00Z"), run(2, "Scan", "skipped"),
                               run(1, "Build", "failure")])  # an older failure of Build no longer counts
    shown = build.check(REPO, "develop")
    assert shown["state"] == "ok" and "in ada/OBP-API on develop passed, up to abcdef123" in shown["text"]
    assert asked == [f"{API}/runs?per_page=30&branch=develop"]


def test_failing_names_the_workflow_commit_job_and_step(monkeypatch):
    fake(monkeypatch, [run(5, "Build", "failure")],
         [{"name": "compile", "conclusion": "success", "steps": []},
          {"name": "test (3, v6 only)", "conclusion": "failure",
           "steps": [{"name": "Set up job", "conclusion": "success"}, {"name": "Run tests", "conclusion": "failure"}]}])
    shown = build.check(REPO, "develop")
    assert shown["state"] == "failing" and shown["url"].endswith("/runs/5")
    assert shown["text"] == "Build failure at abcdef123 in ada/OBP-API on develop: job test (3, v6 only) failed at step Run tests"


def test_running_and_unknown(monkeypatch):
    fake(monkeypatch, [run(7, "Build", None, "in_progress")])
    assert build.check(REPO, None)["state"] == "running"


def test_failure_gives_the_failed_jobs_steps_and_annotations(monkeypatch, config):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(build, "pushed_to", lambda source: (REPO, "develop"))
    def get(url, text=False):
        if "/annotations" in url:
            return [{"path": "obp-api/src/A.scala", "start_line": 12, "annotation_level": "failure",
                     "message": "not found: value x"}, {"annotation_level": "warning", "message": "deprecated"}]
        if "/jobs" in url:
            return {"jobs": [{"id": 9, "name": "compile", "conclusion": "failure",
                              "steps": [{"name": "Build", "conclusion": "failure"}]}]}
        return {"workflow_runs": [run(5, "Build", "failure")]}
    monkeypatch.setattr(build, "_get", get)
    failed = build.failure(config)
    assert failed["key"] == "build:ada/OBP-API:develop:Build:5"
    assert failed["run_id"] == 5 and failed["sha"] == "abcdef1234567"
    assert failed["details"] == "Job compile failed at step Build.\n- obp-api/src/A.scala:12 not found: value x"
    monkeypatch.setattr(build, "_get", lambda url, text=False: {"workflow_runs": [run(6, "Build")]})
    assert build.failure(config) is None


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def test_the_build_is_of_the_repository_and_branch_the_checkout_pushes_to(tmp_path):
    git(tmp_path, "init", "-q", "-b", "develop")
    assert build.pushed_to(str(tmp_path)) is None  # no remote
    git(tmp_path, "remote", "add", "origin", "git@github.com:ada/OBP-API.git")
    assert build.pushed_to(str(tmp_path)) == ("ada/OBP-API", "develop")
    git(tmp_path, "remote", "add", "fork", "https://github.com/bob/OBP-API")
    git(tmp_path, "config", "remote.pushDefault", "fork")
    git(tmp_path, "config", "push.default", "current")
    assert build.pushed_to(str(tmp_path)) == ("bob/OBP-API", "develop")
    git(tmp_path, "remote", "set-url", "fork", "https://gitlab.com/bob/OBP-API")
    assert build.pushed_to(str(tmp_path)) is None  # not GitHub
    assert build.pushed_to("") is None


def test_only_the_workflows_named_count(monkeypatch):
    fake(monkeypatch, [run(3, "Build"), run(2, "Publish", "failure")])
    assert build.check(REPO, "develop", ("Build",))["state"] == "ok"
    assert build.check(REPO, "develop")["state"] == "failing"
    assert build.check(REPO, "develop", ("Nothing",))["state"] == "unknown"


def findings(config):
    store = Store(config.db_path)
    try:
        return [dict(r) for r in store.db.execute("SELECT id, key, status, title FROM findings ORDER BY id")]
    finally:
        store.close()


def test_a_failing_workflow_becomes_one_finding_that_follows_it_and_is_marked_fixed_when_it_passes(monkeypatch, config):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(build, "pushed_to", lambda source: (REPO, "develop"))
    runs = []
    def get(url, text=False):
        if "/annotations" in url:
            return []
        if "/jobs" in url:
            return {"jobs": [{"id": 9, "name": "compile", "conclusion": "failure", "steps": []}]}
        return {"workflow_runs": runs}
    monkeypatch.setattr(build, "_get", get)

    runs[:] = [run(5, "Build", "failure"), run(4, "Scan")]
    assert build.record(config) == {"added": 1, "moved": 0, "fixed": 0, "refreshed": 0}
    assert build.record(config) == {"added": 0, "moved": 0, "fixed": 0, "refreshed": 0}  # the same failed run: nothing new
    first = findings(config)
    assert [(f["key"], f["status"]) for f in first] == [("build:ada/OBP-API:develop:Build:5", "open")]

    runs[:] = [run(6, "Build", "failure", sha="1234567890abc"), run(5, "Build", "failure")]
    assert build.record(config) == {"added": 0, "moved": 1, "fixed": 0, "refreshed": 0}
    moved = findings(config)
    assert moved[0]["id"] == first[0]["id"] and moved[0]["key"].endswith(":Build:6") and "123456789" in moved[0]["title"]

    runs[:] = [run(7, "Build"), *runs]
    assert build.record(config) == {"added": 0, "moved": 0, "fixed": 1, "refreshed": 0}
    assert findings(config)[0]["status"] == "fixed"

    runs[:] = [run(8, "Build", "failure"), *runs]  # broken again: a new finding
    assert build.record(config) == {"added": 1, "moved": 0, "fixed": 0, "refreshed": 0}
    assert [f["status"] for f in findings(config)] == ["fixed", "open"]


def test_running_runs_change_nothing_and_no_checkout_means_no_build(monkeypatch, config):
    monkeypatch.setattr(build, "pushed_to", lambda source: (REPO, "develop"))
    fake(monkeypatch, [run(5, "Build", None, "in_progress")])
    assert build.record(config) == {"added": 0, "moved": 0, "fixed": 0, "refreshed": 0}
    monkeypatch.setattr(build, "pushed_to", lambda source: None)
    assert build.record(config) == {"added": 0, "moved": 0, "fixed": 0, "refreshed": 0} and build.status(config) is None


def test_one_instance_watches_each_build(monkeypatch, config):
    monkeypatch.setattr(build, "pushed_to", lambda source: (REPO, "develop") if source else None)
    a, b = replace(config, name="a", obp_api_source="/x"), replace(config, name="b", obp_api_source="/x")
    c = replace(config, name="c", obp_api_source="/x", build_workflows=("Build",))
    none = replace(config, name="d", obp_api_source="")
    assert [x.name for x in build.watched([a, b, c, none])] == ["a", "c"]


LOG = """2026-11-26T10:56:16.1Z ##[group]Run actions/checkout@v4
2026-11-26T10:56:17.2Z checked out
2026-11-26T10:59:24.1Z AccountApplicationTest:
2026-11-26T11:00:02.5Z ##[group]Run echo "Checking shard 5 log for failing tests..."
2026-11-26T11:00:02.5Z \x1b[36;1mif grep -E "\\*\\*\\* FAILED \\*\\*\\*" maven-build-shard5.log; then\x1b[0m
2026-11-26T11:00:02.6Z 44550-    When We make a request v3.1.0 without all params
2026-11-26T11:00:02.6Z 44554:  Scenario: We will check available funds without params *** FAILED ***
2026-11-26T11:00:02.6Z 44555-  org.json4s.package$MappingException: No usable value for id
2026-11-26T11:00:02.6Z Failing/aborted tests detected in shard 5.
2026-11-26T11:00:02.6Z ##[error]Process completed with exit code 1.
2026-11-26T11:00:03.1Z ##[group]Run actions/upload-artifact@v4
2026-11-26T11:00:03.5Z Artifact maven-build-log-shard5 has been successfully uploaded!"""
STEP = {"name": "Report failing tests", "conclusion": "failure",
        "started_at": "2026-11-26T11:00:02Z", "completed_at": "2026-11-26T11:00:02Z"}


def test_the_log_kept_is_the_failed_steps_failure_lines_without_times():
    lines = build.log_lines(LOG, [STEP])
    assert "  Scenario: We will check available funds without params *** FAILED ***" in "\n".join(lines)
    assert any(line.endswith("MappingException: No usable value for id") for line in lines)
    assert not any("upload-artifact" in line or "checked out" in line or line.startswith("2026-") or "grep" in line
                   for line in lines)


def test_without_failure_lines_the_end_of_the_failed_step_is_kept(monkeypatch):
    monkeypatch.setattr(build, "LOG_LINES", 2)
    quiet = "2026-11-26T11:00:02.1Z one\n2026-11-26T11:00:02.2Z two\n2026-11-26T11:00:02.3Z three\n2026-11-26T11:00:09.0Z later"
    assert build.log_lines(quiet, [STEP]) == ["two", "three"]
    assert build.log_lines("no times at all", []) == ["no times at all"]


def evidence(config):
    store = Store(config.db_path)
    try:
        return store.db.execute("SELECT evidence FROM findings ORDER BY id DESC").fetchone()[0]
    finally:
        store.close()


def test_a_finding_made_without_logs_is_read_again_once_they_can_be_read(monkeypatch, config):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(build, "pushed_to", lambda source: (REPO, "develop"))
    def get(url, text=False):
        if url.endswith("/logs"):
            return LOG
        if "/annotations" in url:
            return []
        if "/jobs" in url:
            return {"jobs": [{"id": 9, "name": "test (5)", "conclusion": "failure", "steps": [STEP]}]}
        return {"workflow_runs": [run(5, "Build", "failure")]}
    monkeypatch.setattr(build, "_get", get)
    assert build.record(config)["added"] == 1
    assert build.LOG_MARK not in evidence(config)
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    assert build.record(config) == {"added": 0, "moved": 0, "fixed": 0, "refreshed": 1}
    assert "check available funds without params *** FAILED ***" in evidence(config)
    assert build.record(config)["refreshed"] == 0  # read once


def test_when_maven_says_an_artifact_is_unavailable_the_line_saying_why_is_kept(monkeypatch):
    monkeypatch.setattr(build, "BEFORE", 1)
    monkeypatch.setattr(build, "AFTER", 0)
    bom = "com.fasterxml.jackson:jackson-bom:pom:2.18.7"
    log = "\n".join([f"[INFO] Artifact {bom} is present in the local repository, but cached from a remote repository ID "
                     "that is unavailable in current build context, verifying that is downloadable from [central]",
                     "Downloading from a: x", "Downloading from b: y", "Downloading from central: z",
                     f"[ERROR] Non-resolvable import POM: {bom} (present, but unavailable): status code: 429"])
    lines = build.log_lines(log, [])
    assert lines[0].startswith("[INFO] Artifact") and lines[1] == "..." and lines[-1].endswith("429")


def test_an_open_finding_is_read_again_once_after_a_restart(monkeypatch, config):
    monkeypatch.setenv("GITHUB_TOKEN", "a-token")
    monkeypatch.setattr(build, "pushed_to", lambda source: (REPO, "develop"))
    def get(url, text=False):
        if url.endswith("/logs"):
            return LOG
        if "/annotations" in url:
            return []
        if "/jobs" in url:
            return {"jobs": [{"id": 9, "name": "test (5)", "conclusion": "failure", "steps": [STEP]}]}
        return {"workflow_runs": [run(6, "Build", "failure")]}
    monkeypatch.setattr(build, "_get", get)
    assert build.record(config)["added"] == 1 and build.record(config)["refreshed"] == 0
    monkeypatch.setattr(build, "_read_since_start", set())  # Senti was restarted
    assert build.record(config)["refreshed"] == 1 and build.record(config)["refreshed"] == 0


def test_a_run_going_does_not_hide_that_the_run_before_it_failed(monkeypatch, config):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(build, "pushed_to", lambda source: (REPO, "develop"))
    # A newer commit's run of Build is still going; the run before it failed
    runs = [run(9, "Build", None, "in_progress", sha="1111111111111", created="2026-12-05T11:45:00Z"),
            run(8, "Scan", "skipped"), run(7, "Build", "failure", sha="2222222222222", created="2026-12-05T07:30:00Z")]
    fake(monkeypatch, runs, [{"id": 3, "name": "test (6)", "conclusion": "failure",
                              "steps": [{"name": "Report failing tests", "conclusion": "failure"}]}])
    shown = build.check(REPO, "develop")
    assert shown["state"] == "running" and shown["fixable"] is True
    jobs_only = build._get
    monkeypatch.setattr(build, "_get", lambda url, text=False: [] if "/annotations" in url else jobs_only(url))
    assert "running at 111111111" in shown["text"] and "its run before, at 222222222, failure" in shown["text"]
    # Fix the build fixes that failure without waiting for the run going
    failed = build.failure(config)
    assert failed["run_id"] == 7 and failed["key"] == "build:ada/OBP-API:develop:Build:7"
    # A run going after one that passed is only running, with nothing to fix
    fake(monkeypatch, [runs[0], run(7, "Build", sha="2222222222222")])
    assert "fixable" not in build.check(REPO, "develop") and build.failure(config) is None


# The failure of 14 December 2026: two messages in ErrorMessages.scala had the same number
DUPLICATED = {"key": "build:ada/OBP-API:develop:Build:5", "evidence": (
    "https://github.com/ada/OBP-API/actions/runs/5\nJob test (2) failed at step Run tests.\n"
    "- obp-api/src/test/scala/code/util/DuplicatedMessagesTest.scala:30 OBP-35069 is used twice in ErrorMessages.scala")}
HONGWEI = {"number": 3010, "title": "Consent access fixes", "updated_at": "2026-12-14T14:20:00Z",
           "html_url": "https://github.com/OpenBankProject/OBP-API/pull/3010", "user": {"login": "hongwei1"}}


def pull_requests(monkeypatch, pulls, commits, files, down=False):
    """A GitHub with these open pull requests, their commits and each commit's files; `down`: it does not answer."""
    asked = []
    def get(url, text=False):
        asked.append(url)
        if down:
            raise httpx.ConnectError("GitHub does not answer")
        if "/actions/runs/5" in url:
            return {"id": 5, "head_sha": "eb66ac61c0000", "head_commit": {"timestamp": "2026-12-14T14:00:00Z"}}
        if "/pulls?" in url:
            return pulls
        if "/commits?" in url:
            return commits[int(url.split("/pulls/")[1].split("/")[0])]
        return {"files": [{"filename": f} for f in files[url.rsplit("/", 1)[1]]]}
    monkeypatch.setattr(build, "_get", get)
    monkeypatch.setattr(build, "merged_into", lambda source, own: "OpenBankProject/OBP-API")
    return asked


def commit(sha, message, date):
    return {"sha": sha, "commit": {"message": message, "committer": {"date": date}}}


def test_an_open_pull_request_with_a_newer_commit_to_a_file_the_failure_names_already_fixes_it(monkeypatch, config):
    asked = pull_requests(monkeypatch, [HONGWEI], {3010: [
        commit("0ld", "tidy the consent code", "2026-12-14T09:00:00Z"),
        commit("17422c61a", "give the consent access storage error its own code, OBP-35070\n\nmore", "2026-12-14T14:19:00Z")]},
        {"17422c61a": ["obp-api/src/main/scala/code/api/util/ErrorMessages.scala"]})
    found = build.fixed_in_pull_request(config, DUPLICATED)
    assert found["text"] == ("Already being fixed in pull request #3010 by hongwei1: give the consent access storage "
                             "error its own code, OBP-35070")
    assert found["url"] == "https://github.com/OpenBankProject/OBP-API/pull/3010"
    assert "https://api.github.com/repos/OpenBankProject/OBP-API/pulls?state=open" in asked[1]
    assert not any(url.endswith("/commits/0ld") for url in asked)  # older than the failure: its files are not read


def test_an_unrelated_or_older_pull_request_does_not_count(monkeypatch, config):
    other = {**HONGWEI, "number": 3011, "title": "Add a bank endpoint"}
    stale = {**HONGWEI, "number": 2999, "title": "Old work on ErrorMessages.scala", "updated_at": "2026-12-01T10:00:00Z"}
    pull_requests(monkeypatch, [other, stale], {
        3011: [commit("abc", "add the endpoint", "2026-12-14T15:00:00Z")],
        2999: [commit("def", "change ErrorMessages.scala", "2026-12-01T10:00:00Z")]},
        {"abc": ["obp-api/src/main/scala/code/api/v6_0_0/APIMethods600.scala"],
         "def": ["obp-api/src/main/scala/code/api/util/ErrorMessages.scala"]})
    assert build.fixed_in_pull_request(config, DUPLICATED) is None


def test_a_pull_request_whose_title_names_the_failing_test_already_fixes_it(monkeypatch, config):
    named = {**HONGWEI, "title": "Make DuplicatedMessages pass again"}
    pull_requests(monkeypatch, [named], {}, {})
    assert build.fixed_in_pull_request(config, DUPLICATED)["text"].endswith(": Make DuplicatedMessages pass again")


def test_when_github_does_not_answer_no_pull_request_is_said_to_fix_it(monkeypatch, config):
    pull_requests(monkeypatch, [HONGWEI], {}, {}, down=True)
    assert build.fixed_in_pull_request(config, DUPLICATED) is None


def test_pull_requests_are_looked_for_on_the_upstream_remote_else_the_builds_own_repository(tmp_path):
    git(tmp_path, "init", "-q", "-b", "develop")
    assert build.merged_into(str(tmp_path), "hongwei1/OBP-API") == "hongwei1/OBP-API"
    git(tmp_path, "remote", "add", "upstream", "https://github.com/OpenBankProject/OBP-API.git")
    assert build.merged_into(str(tmp_path), "hongwei1/OBP-API") == "OpenBankProject/OBP-API"
