"""A service's build on GitHub Actions: the workflows of the repository its checkout pushes to, on the branch it
pushes to (git's @{push}; without an upstream, the remote git would push the current branch to). With `workflows` in the
service's senti.toml entry only those workflows count; without it, all of them. A service with no checkout, or whose
checkout pushes somewhere other than GitHub, has no build.

The latest run of each workflow counted: OK when all of them passed (or were skipped), failing when one failed, with
which workflow, at which commit, and which job and step, running while one is still going. Shown at the top of the
page, asked of GitHub at most every CHECK_SECONDS, shared by the instances whose checkouts push to the same place.

Senti also checks by itself, every WATCH_SECONDS while `senti run` runs (watch_forever): a workflow whose latest run
failed becomes a finding, "Fix the build", in the first instance that watches that build. While the workflow keeps
failing, the same finding follows its latest failed run. When its latest run passes, the finding is marked fixed,
unless the person has already acted on it or dismissed it. If it fails again later, that is a new finding. Each time a
build finding is added or moves on to a later failed run, Senti queues Fix the build for it by itself, ahead of the other
fixes (fixer.fix_failing_builds), unless the person put it off or dismissed it. The fix is staged for review, as usual.
Before queuing it, and again before that fix starts, Senti looks for an open pull request that already fixes the failure
(fixed_in_pull_request); if there is one, the finding says so and stays open, and Fix this still fixes it on request.

GITHUB_TOKEN, if set, is sent along: for a private repository, a higher rate limit, and a failed job's log (GitHub serves
job logs only to a logged-in caller, even for a public repository). Of the log, Senti keeps the failed steps' failure lines.
Without it GitHub allows 60 requests an hour, which is why Senti checks by itself only every quarter of an hour.
"""

import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime

import httpx

from .config import Config
from .store import Store

logger = logging.getLogger(__name__)

CHECK_SECONDS = 300  # the page's view of the build is at most this old
WATCH_SECONDS = 900  # how often Senti checks by itself
FIRST_WATCH_SECONDS = 60  # the first check, soon after Senti starts
GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$")
PASSED = {"success", "skipped", "neutral"}
STILL_OPEN = ("open", "suggested", "accepted", "later")  # a build finding Senti may still move on or mark fixed
KEY_PREFIX = "build:"
LOG_LINES = 150  # Fix the build: of each failed step's log, at most this many lines
LOG_MARK = "From its log"  # what a finding's evidence says before the log lines; without it, the log was not read
FAILURE_LINE = re.compile(r"\*\*\* (?:FAILED|RUN ABORTED|SUITE ABORTED) \*\*\*|\[ERROR\]|^##\[error\]|\berror:|"
                          r"\bFAIL(?:ED)?\b|Tests? failed|AssertionError|Exception:")
BEFORE, AFTER = 3, 12  # lines kept around each failure line
UNAVAILABLE = re.compile(r"([\w.-]+:[\w.-]+:[\w.-]+:[\w.-]+) \(present, but unavailable\)")  # Maven names the artifact
ECHOED = re.compile(r"^(?:\x1b\[36;1m|##\[(?:group|endgroup)\])")  # the step's own script, which GitHub prints first
STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ?")
DETAILS_MAX = 12000
_cache: dict[tuple, tuple[float, dict]] = {}
_lock = threading.Lock()
_read_since_start: set[str] = set()  # the failed runs whose logs this process has read: each is read again once after a restart


def _get(url: str, text: bool = False) -> dict | str:
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    response = httpx.get(url, headers=headers, timeout=30 if text else 10, follow_redirects=text)
    response.raise_for_status()
    return response.text if text else response.json()


def _git(source: str, *args: str) -> str:
    out = subprocess.run(["git", "-C", source, *args], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def pushed_to(source: str) -> tuple[str, str | None] | None:
    """(owner/repo, branch): the GitHub repository and branch the checkout pushes to; None if it pushes elsewhere or
    there is no checkout. The branch is None on a detached HEAD: then every branch's runs count."""
    if not source:
        return None
    push = _git(source, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}")  # e.g. origin/develop
    remote, _, branch = push.partition("/")
    if not push:  # no upstream yet: the remote git would push to, by its own order, and the current branch
        branch = _git(source, "symbolic-ref", "--short", "-q", "HEAD")  # "" on a detached HEAD
        remote = next((r for r in (_git(source, "config", f"branch.{branch}.pushRemote") if branch else "",
                                   _git(source, "config", "remote.pushDefault"),
                                   _git(source, "config", f"branch.{branch}.remote") if branch else "") if r),
                      "origin")
    m = GITHUB_REMOTE.search(_git(source, "remote", "get-url", "--push", remote))
    return (f"{m['owner']}/{m['repo']}", branch or None) if m else None


def actions_page(repo: str) -> str:
    return f"https://github.com/{repo}/actions"


def _latest(runs: list[dict], workflows: tuple[str, ...] = ()) -> dict:
    """The latest run of each workflow counted, by workflow name."""
    latest = {}
    for run in runs:  # newest first: the first run of each workflow is its latest
        if not workflows or run["name"] in workflows:
            latest.setdefault(run["name"], run)
    return latest


def _failed(latest: dict) -> list[dict]:
    return [r for r in latest.values() if r["status"] == "completed" and r["conclusion"] not in PASSED]


def _runs(repo: str, branch: str | None) -> list[dict]:
    return _get(f"https://api.github.com/repos/{repo}/actions/runs?per_page=30"
                + (f"&branch={branch}" if branch else ""))["workflow_runs"]


def latest_runs(repo: str, branch: str | None, workflows: tuple[str, ...] = ()) -> dict:
    return _latest(_runs(repo, branch), workflows)


def latest_finished(runs: list[dict], workflows: tuple[str, ...] = ()) -> dict:
    """The latest finished run of each workflow counted: what a run still going would otherwise hide."""
    return _latest([r for r in runs if r["status"] == "completed"], workflows)


def status(config: Config) -> dict | None:
    """{state: ok | failing | running | unknown, text, url, at}, or None when the service has no build. `at`: when the
    run shown finished (or started, while it runs), in Unix seconds, when GitHub said."""
    where = pushed_to(config.obp_api_source)
    if not where:
        return None
    key = (*where, config.build_workflows)
    with _lock:
        cached = _cache.get(key)
        if cached and time.time() - cached[0] < CHECK_SECONDS:
            return cached[1]
    shown = check(*where, config.build_workflows)
    with _lock:
        _cache[key] = (time.time(), shown)
    return shown


def check(repo: str, branch: str | None, workflows: tuple[str, ...] = ()) -> dict:
    url = actions_page(repo)
    on = f" on {branch}" if branch else ""
    try:
        runs = _runs(repo, branch)
        latest = _latest(runs, workflows)
        if not latest:
            named = f" of {', '.join(workflows)}" if workflows else ""
            return {"state": "unknown", "text": f"No GitHub Actions runs{named} in {repo}{on} yet", "url": url}
        failed = _failed(latest)
        going = [r for r in latest.values() if r["status"] != "completed"]
        if failed:
            run = failed[0]
            jobs = _get(f"https://api.github.com/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            why = [f"job {j['name']} failed" + (f" at step {s['name']}" if (s := next(
                (s for s in j.get("steps", []) if s.get("conclusion") == "failure"), None)) else "")
                   for j in jobs if j.get("conclusion") not in PASSED | {None}]
            return {"state": "failing", "url": run["html_url"], "at": _when(run.get("updated_at")),
                    "text": f"{run['name']} {run['conclusion'].replace('_', ' ')} at {run['head_sha'][:9]} in {repo}{on}"
                            + (f": {'; '.join(why)}" if why else "")}
        newest = max(latest.values(), key=lambda r: r["created_at"])
        if going:
            # A run going after one that failed: Fix the build still fixes that failure, which the new run may or may not
            before = _failed(latest_finished(runs, tuple(r["name"] for r in going)))
            if before:
                return {"state": "running", "url": going[0]["html_url"], "fixable": True,
                        "at": _when(going[0].get("run_started_at") or going[0].get("created_at")),
                        "text": f"{going[0]['name']} is running at {going[0]['head_sha'][:9]} in {repo}{on}; its run before, "
                                f"at {before[0]['head_sha'][:9]}, {before[0]['conclusion'].replace('_', ' ')}"}
            return {"state": "running", "url": going[0]["html_url"],
                    "at": _when(going[0].get("run_started_at") or going[0].get("created_at")),
                    "text": f"{going[0]['name']} is running at {going[0]['head_sha'][:9]} in {repo}{on}; the others passed"}
        return {"state": "ok", "url": newest["html_url"], "at": _when(newest.get("updated_at")),
                "text": f"Build OK: the latest run of each workflow in {repo}{on} passed, up to {newest['head_sha'][:9]}"}
    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.warning("Could not read the build of %s: %s", repo, e)
        return {"state": "unknown", "text": f"Could not read the build from GitHub: {e}"[:300], "url": url}


def _when(stamp: str | None) -> int | None:
    """GitHub's time (2026-12-09T12:47:43Z) in Unix seconds, or None."""
    try:
        return int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()) if stamp else None
    except ValueError:
        return None


def _details(repo: str, run: dict) -> str:
    """The failed jobs and steps of a run, GitHub's error annotations and (with GITHUB_TOKEN, which job logs need)
    what matters in each failed job's log (log_lines)."""
    api = f"https://api.github.com/repos/{repo}"
    details = []
    for job in _get(f"{api}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]:
        if job.get("conclusion") in PASSED | {None}:
            continue
        steps = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
        details.append(f"Job {job['name']} failed" + (f" at step {', '.join(steps)}" if steps else "") + ".")
        try:  # a job is a check run: its annotations are the errors GitHub picked out
            notes = _get(f"{api}/check-runs/{job['id']}/annotations?per_page=50")
            details += [f"- {a.get('path') or ''}:{a.get('start_line') or ''} {a.get('message', '').strip()}"[:600]
                        for a in notes if a.get("annotation_level") == "failure"]
        except httpx.HTTPError as e:
            logger.warning("Could not read the annotations of job %s: %s", job["id"], e)
        if os.environ.get("GITHUB_TOKEN"):
            try:
                log = _get(f"{api}/actions/jobs/{job['id']}/logs", text=True)
                failed_steps = [s for s in job.get("steps", []) if s.get("conclusion") == "failure"]
                details.append(f"{LOG_MARK}:\n" + "\n".join(log_lines(log, failed_steps)))
            except httpx.HTTPError as e:
                logger.warning("Could not read the log of job %s: %s", job["id"], e)
    return "\n".join(details)[-DETAILS_MAX:]


def _second(iso: str | None) -> str | None:
    return iso[:19] if iso else None


def log_lines(log: str, failed_steps: list[dict]) -> list[str]:
    """What matters in a failed job's log: the lines of its failed steps (by their start and end times, which each
    log line carries), without the times or the steps' own scripts; of those, each failure line (a failed or aborted test, an error) with the
    lines around it; else the end of the steps. At most LOG_LINES."""
    lines = []
    windows = [(_second(s.get("started_at")), _second(s.get("completed_at"))) for s in failed_steps]
    for raw in log.splitlines():
        m = STAMP.match(raw)
        at = m.group(1) if m else None
        if windows and at and not any(start and end and start <= at <= end for start, end in windows):
            continue
        line = raw[m.end():] if m else raw
        if not ECHOED.match(line):
            lines.append(line)
    lines = lines or [line for line in (STAMP.sub("", raw) for raw in log.splitlines()) if not ECHOED.match(line)]
    hits = [i for i, line in enumerate(lines) if FAILURE_LINE.search(line)]
    if not hits:
        return lines[-LOG_LINES:]
    hits = sorted(set(hits) | set(_why_unavailable(lines, hits)))
    keep: list[int] = []
    for i in hits:
        keep += [j for j in range(max(0, i - BEFORE), min(len(lines), i + AFTER + 1)) if not keep or j > keep[-1]]
    picked, last = [], None
    for j in keep[:LOG_LINES]:
        if last is not None and j != last + 1:
            picked.append("...")
        picked.append(lines[j])
        last = j
    return picked


def _why_unavailable(lines: list[str], hits: list[int]) -> list[int]:
    """When Maven says an artifact is "present, but unavailable", the reason is said earlier, on the first line that
    names that artifact, such as "cached from a remote repository ID that is unavailable in current build context"."""
    named = {m.group(1) for i in hits for m in UNAVAILABLE.finditer(lines[i])}
    first = {}
    for i, line in enumerate(lines):
        for artifact in named:
            if artifact not in first and artifact in line and not UNAVAILABLE.search(line):
                first[artifact] = i
    return list(first.values())


def _workflow_prefix(repo: str, branch: str | None, workflow: str) -> str:
    """What the keys of one workflow's build findings start with; the failed run's id follows."""
    return f"{KEY_PREFIX}{repo}:{branch or ''}:{workflow}:"


def failure(config: Config) -> dict | None:
    """What failed in the latest failing run, for Fix the build: {key, run_id, name, sha, url, repo, branch, details}.
    None when no workflow is failing. Asked of GitHub now, not cached."""
    where = pushed_to(config.obp_api_source)
    if not where:
        return None
    repo, branch = where
    # The latest finished run of each workflow: a run still going (a newer commit's) does not hide that the one
    # before it failed, so the build can be fixed without waiting for it
    failed = _failed(latest_finished(_runs(repo, branch), config.build_workflows))
    if not failed:
        return None
    return _failure(repo, branch, failed[0])


def _failure(repo: str, branch: str | None, run: dict) -> dict:
    return {"key": _workflow_prefix(repo, branch, run["name"]) + str(run["id"]), "run_id": run["id"],
            "name": run["name"], "sha": run["head_sha"], "url": run["html_url"], "repo": repo, "branch": branch,
            "details": _details(repo, run)}


def as_finding(failed: dict) -> dict:
    """A failing run as a finding."""
    on = f" on {failed['branch']}" if failed.get("branch") else ""
    return {
        "key": failed["key"], "category": "bug",
        "title": f"Fix the build: {failed['name']} fails at {failed['sha'][:9]}",
        "summary": f"The {failed['name']} workflow on GitHub Actions fails at {failed['sha'][:9]} in "
                   f"{failed.get('repo', 'the repository')}{on}.",
        "evidence": f"{failed['url']}\n{failed['details']}",
        "hypothesis": "See the failed jobs, steps and log above.",
        "files": [], "signature_ids": [],
        "suggested_fix": "Find from the failure above why the build fails (a compile error or a failing test), and "
                         "change the code, or the test if the test is wrong, so it passes.",
        "impact": 5, "confidence": 1, "effort": 2, "trend": "new"}


def _still_open(store: Store, prefix: str) -> list:
    return store.db.execute(
        f"SELECT id, key FROM findings WHERE substr(key, 1, ?) = ? AND status IN ({', '.join('?' * len(STILL_OPEN))})",
        (len(prefix), prefix, *STILL_OPEN)).fetchall()


def record(config: Config) -> dict:
    """Bring the build findings up to date with the latest run of each workflow counted: a failing workflow's
    finding is added or follows its latest failed run; a passing workflow's open finding is marked fixed. A finding
    made before Senti could read job logs (no GITHUB_TOKEN then) is read again once it can.
    Returns how many were added, moved on to a later run, marked fixed and read again (all 0 if there is no build)."""
    where = pushed_to(config.obp_api_source)
    if not where:
        return {"added": 0, "moved": 0, "fixed": 0, "refreshed": 0}
    repo, branch = where
    latest = latest_runs(repo, branch, config.build_workflows)
    done = {"added": 0, "moved": 0, "fixed": 0, "refreshed": 0}
    store = Store(config.db_path)
    try:
        for name, run in latest.items():
            if run["status"] != "completed":
                continue
            prefix = _workflow_prefix(repo, branch, name)
            still = _still_open(store, prefix)
            if run["conclusion"] in PASSED:
                for row in still:
                    store.add_feedback(row["id"], "fixed", f"{name} passes again at {run['head_sha'][:9]}.", 0,
                                       from_sentinel=True)
                    done["fixed"] += 1
                continue
            key = prefix + str(run["id"])
            known = store.db.execute("SELECT evidence, status FROM findings WHERE key = ?", (key,)).fetchone()
            if known:  # this failed run is a finding already: read its logs again if they can now be read, or once
                # after a restart, so a newer Senti picks what matters in them again
                if (os.environ.get("GITHUB_TOKEN") and known["status"] in STILL_OPEN
                        and (LOG_MARK not in (known["evidence"] or "") or key not in _read_since_start)):
                    store.upsert_finding(as_finding(_failure(repo, branch, run)))
                    _read_since_start.add(key)
                    done["refreshed"] += 1
                continue
            if still:  # the workflow still fails, at a later run: its finding follows it
                store.db.execute("UPDATE findings SET key = ? WHERE id = ?", (key, still[0]["id"]))
                done["moved"] += 1
            else:
                done["added"] += 1
            store.upsert_finding(as_finding(_failure(repo, branch, run)))
            _read_since_start.add(key)
        store.commit()
    finally:
        store.close()
    return done


PULLS_MAX = 20  # of the open pull requests, the most recently updated are looked at
COMMITS_MAX = 10  # of a pull request's commits newer than the failure, the newest whose files are read
NAMED_FILE = re.compile(r"\b([\w-]+\.(?:scala|java|kt|py|rs|go|ts|js|svelte|vue|sql|xml|props|toml|ya?ml|json))\b")
NAMED_TEST = re.compile(r"\b([A-Z]\w*?)(Tests?|Spec|Suite)\b")
TEST_NAME_MIN = 8  # a shorter test name (Api, from ApiTest) would match too many titles


def merged_into(source: str, own: str) -> str:
    """The GitHub repository the service's code is merged into: the remote named upstream, else the build's own."""
    m = GITHUB_REMOTE.search(_git(source, "remote", "get-url", "upstream")) if source else None
    return f"{m['owner']}/{m['repo']}" if m else own


def _named(evidence: str) -> tuple[set[str], set[str]]:
    """The file names (without folders) and the test names a failure's evidence names."""
    tests = set()
    for m in NAMED_TEST.finditer(evidence):  # ErrorMessagesTest names the test ErrorMessages too
        tests |= {name for name in (m.group(0), m.group(1)) if len(name) >= TEST_NAME_MIN}
    return set(NAMED_FILE.findall(evidence)), tests


def _names_a_test(text: str, tests: set[str]) -> bool:
    return any(test.lower() in text.lower() for test in tests)


def fixed_in_pull_request(config: Config, finding: dict) -> dict | None:
    """An open pull request on the repository the code is merged into that already fixes a build finding's failure:
    one with a commit newer than the failed run's commit that changes a file the failure names, or whose title or a
    commit message names the failing test. {number, url, author, text}, or None when there is none or GitHub cannot
    be reached (then the fix goes ahead as usual)."""
    repo, run_id = finding["key"][len(KEY_PREFIX):].split(":")[0], finding["key"].rsplit(":", 1)[1]
    files, tests = _named(finding.get("evidence") or "")
    if not files and not tests:
        return None
    api = "https://api.github.com/repos"
    try:
        run = _get(f"{api}/{repo}/actions/runs/{run_id}")
        since = _when((run.get("head_commit") or {}).get("timestamp") or run.get("created_at")) or 0
        target = merged_into(config.obp_api_source, repo)
        pulls = _get(f"{api}/{target}/pulls?state=open&sort=updated&direction=desc&per_page={PULLS_MAX}")
        for pull in pulls:
            if (_when(pull.get("updated_at")) or 0) < since:
                break  # newest updated first: this one and those after it have nothing newer than the failure
            if _names_a_test(pull["title"], tests):
                return _fixing(pull, pull["title"])
            commits = _get(f"{api}/{target}/pulls/{pull['number']}/commits?per_page=100")
            read = 0
            for commit in reversed(commits):  # newest first
                subject = commit["commit"]["message"].splitlines()[0] if commit["commit"]["message"] else ""
                if _names_a_test(commit["commit"]["message"], tests):
                    return _fixing(pull, subject)
                if not files or read >= COMMITS_MAX or (_when(commit["commit"]["committer"]["date"]) or 0) <= since:
                    continue
                read += 1
                changed = _get(f"{api}/{target}/commits/{commit['sha']}").get("files", [])
                if any(f["filename"].rsplit("/", 1)[-1] in files for f in changed):
                    return _fixing(pull, subject)
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as e:
        logger.warning("Could not look for an open pull request that fixes the build of %s: %s", repo, e)
    return None


def _fixing(pull: dict, what: str) -> dict:
    author = (pull.get("user") or {}).get("login") or "someone"
    return {"number": pull["number"], "url": pull["html_url"], "author": author,
            "text": f"Already being fixed in pull request #{pull['number']} by {author}: {what or pull['title']}"}


def watched(configs: list[Config]) -> list[Config]:
    """For each build (repository, branch and workflows counted), the first instance that watches it."""
    seen, chosen = set(), []
    for c in configs:
        where = pushed_to(c.obp_api_source)
        if where and (key := (*where, c.build_workflows)) not in seen:
            seen.add(key)
            chosen.append(c)
    return chosen


def watch_forever(configs: list[Config], stopped: threading.Event) -> None:
    delay = FIRST_WATCH_SECONDS
    while not stopped.wait(delay):
        delay = WATCH_SECONDS
        for config in watched(configs):  # read again each time: a checkout may have moved to another branch
            try:
                done = record(config)
                if any(done.values()):
                    logger.info("Build of %s (%s): %s", pushed_to(config.obp_api_source), config.name, done)
                if done["added"] or done["moved"]:  # a new failed run: try to fix it straight away
                    from . import fixer  # fixer imports this module
                    queued = fixer.fix_failing_builds(config)
                    if queued:
                        logger.info("Queued Fix the build for %s (%s): findings %s", pushed_to(config.obp_api_source),
                                    config.name, queued)
            except (httpx.HTTPError, KeyError, ValueError) as e:
                logger.warning("Could not read the build of %s: %s", config.name, e)
