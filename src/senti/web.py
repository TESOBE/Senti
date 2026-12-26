"""`senti ui`: a small local web page to read findings and respond to them, one tab per OBP-API instance.
Standard library only.

It reads and writes `sentinel.db`, and reads commit dates and authors from the OBP-API checkout with git; no calls
to OBP-API. A running commit missing from the checkout is looked up on GitHub (OBP_API_GITHUB_REPO), once. It has no login, so it listens on
127.0.0.1 by default. Requests whose Host or Origin is not the address it serves are refused, so a web page
open in the same browser cannot use it (DNS rebinding, cross-site POSTs).
"""

import html
import ipaddress
import json
from datetime import datetime
import logging
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from urllib.parse import parse_qs, quote, unquote, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

import httpx

from . import (build, classes, code_lines, commits, covered, fixer, focus, goals, held, items, history, iso27001, model, preferences, probes, recheck, replies, resilience, scoring,
               setup_page, sonar, states, wanted)
from .packs.obp import signal_channels
from .analyst import Analyst, check_claude, decide, pid_alive, unavailable_reason
from .config import Config, current_setup, env_setup_notice
from .digest import top_up
from .health import health
from .iso_controls import NAMES as ISO_NAMES
from .kinds import kind_of
from .packs.obp import help as obp_help
from .scanner import Scanner
from .source import Reviews, progress
from .store import SOURCES, source_of, COMMENT, GRADES, VERDICTS, Store, now, priority_parts_of_row
from .summary import api_usage, coverage, signature_rows

logger = logging.getLogger(__name__)

OVERVIEW_HOURS = 6
STEPS_SHOWN = 40
WAITING_SHOWN = 5
WORDS = re.compile(r"[A-Za-z]{3}")
FEEDBACK_PATH = re.compile(r"^/api/findings/(\d+)/feedback$")
UNDO_PATH = re.compile(r"^/api/findings/(\d+)/undo$")
TRACE_PATH = re.compile(r"^/api/findings/(\d+)/trace$")
RECHECK_PATH = re.compile(r"^/api/findings/(\d+)/recheck$")
FIX_PATH = re.compile(r"^/api/findings/(\d+)/fix$")
ALLOW_AND_FIX_PATH = re.compile(r"^/api/findings/(\d+)/allow-and-fix$")  # {"paths": [...], "tests": bool}
FIX_ACTION_PATH = re.compile(r"^/api/findings/(\d+)/fix/(stage|unstage|commit|discard|front|unqueue)$")  # front: Move to front; unqueue: Remove from queue
FIX_LOG_PATH = re.compile(r"^/api/findings/(\d+)/fix-log$")
LINES_PATH = re.compile(r"^/api/findings/(\d+)/lines$")  # the lines of code the finding names
SWEEP_PATH = "/api/findings/recheck-security"
SONAR_SCAN_PATH = "/api/sonar-scan"  # Scan for Focus: GET its progress, POST to read SonarCloud now
MAY_CHANGE_PATH = "/api/may-change"  # Always allow: POST {"path"} adds it to the service's may_change in senti.toml
RECHECK_STATES_PATH = "/api/recheck-states"  # Recheck states: POST to check the findings and fixes against git and SonarCloud
QUEUE_TESTS_PATH = "/api/fix-queue/tests"
QUEUE_FOCUS_SERVICE_PATH = "/api/fix-queue/focus-service"  # the grid's Focus: every instance of one service
QUEUE_FOCUS_PATH = "/api/fix-queue/focus"  # Focus on this instance: the other queues hold back while it has work
QUEUE_ORDER_PATH = "/api/fix-queue/order"  # {"efficient": true}: Apply efficient queue order; false: Undo queue order
FIX_BUILD_PATH = "/api/fix-queue/fix-the-build"
FIX_RATED_PATH = "/api/fix-queue/fix-all-rated"
QUEUE_PAUSE_PATH = re.compile(r"^/api/fix-queue/(pause|resume)$")  # so the person can commit without a fix starting
CLAUDE_CHECK_PATH = "/api/claude-check"
COMMITS_POST_PATH = re.compile(r"^/api/commits/(suggest|groups|stage|revert|commit|fetch|pull|pull-rebase|push|explain|discuss)$")
COMMITS_BODY_BYTES = 200_000  # the groups of a large change: every path and message
MAX_BODY_BYTES = 10_000
NOTICED_PATH = "/api/noticed"
ATTACHMENT_MAX_CHARS = 1_000_000  # a log file the person adds to an observation
NOTICED_BODY_BYTES = 6 * ATTACHMENT_MAX_CHARS + MAX_BODY_BYTES  # in JSON a character can take up to 6 bytes (\u0000)
WANTED_PATH = "/api/wanted"  # feature requests
ISO27001_PATH = "/api/iso27001"  # the findings by ISO 27001 control, and the tools the evidence comes from
RESILIENCE_PATH = "/api/resilience"  # the Resilience score, its parts, trend and probes
PROBE_PATH = "/api/resilience/probe"  # queue a careless-edit probe now
COVERAGE_PATH = "/api/resilience/coverage"  # queue a measure of test coverage now
# An instance's own pages: /service/<service>/instance/<instance>/<page>, and /findings/<number> for one finding. The
# same list is in addresses.js. Each maps to the file that serves it: ui.html shows only the part its path names.
INSTANCE_PAGES = {"findings": "ui.html", "watching": "ui.html", "analyst": "ui.html", "source-review": "ui.html",
                  "sonarcloud": "ui.html", "goals": "goals.html", "features": "features.html",
                  "observations": "make-observation.html", "resilience": "resilience.html", "iso27001": "iso27001.html"}
SERVICE_PAGES = {"changes": "changes.html"}  # a service's own pages: /service/<service>/<page>
INSTANCE_PAGE_PATH = re.compile(r"^/service/([^/]+)/instance/([^/]+)(?:/([a-z0-9-]+)(?:/(\d+))?)?/?$")
SERVICE_PAGE_PATH = re.compile(r"^/service/([^/]+)(?:/([a-z0-9-]+))?/?$")
GOALS_PATH = "/api/goals"  # the instance's goals, each with its steps; POST: add one
GOAL_ACTION_PATH = re.compile(r"^/api/goals/(\d+)/(step|close|reopen)$")
WANTED_TEXT_PATH = re.compile(r"^/api/wanted/(\d+)/text$")  # Edit a feature request: body {"text"}
ITEM_ACTION_PATH = re.compile(r"^/api/items/(noticed|wanted|goal)/(\d+)/(delete|move)$")  # body for move: {"to"}
ADDRESS_PATH = "/api/resilience/address"  # Address this: an issue on the page, as a feature request or an observation
COMMIT_HASH = re.compile(r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")  # at least one letter: not a plain number
SLOW_REQUEST_SECONDS = 1.0  # a request that takes this long or longer is logged, with how long it took
_commits: dict[tuple[str, str], dict | None] = {}  # commits never change, so neither do their dates and authors


def commit_info(source: str | None, sha: str) -> dict | None:
    """Date (author date, epoch seconds) and author of commit `sha` in the OBP-API checkout, or None if it is not a commit there."""
    if not source:
        return None
    if (source, sha) not in _commits:
        try:
            out = subprocess.run(["git", "-C", source, "show", "-s", "--format=%at%x09%an", f"{sha}^{{commit}}", "--"],
                                 capture_output=True, text=True, timeout=5)
            ts, _, author = out.stdout.strip().partition("\t")
            _commits[(source, sha)] = {"ts": int(ts), "author": author} if out.returncode == 0 and author else None
        except (OSError, subprocess.TimeoutExpired):
            return None  # not cached: try again next time
    return _commits[(source, sha)]


COMMIT_LOOKUP_RETRY_SECONDS = 15 * 60  # a commit neither the checkout nor GitHub knew, or GitHub refused to tell: ask again after this
_commit_lookups: dict[tuple[str | None, str, str], tuple[float, dict | None]] = {}  # what each lookup found, and when
_commits_looked_up_now: set[tuple[str | None, str, str]] = set()  # lookups running in the background
_commit_lookups_lock = threading.Lock()


def running_commit(store: Store, config: Config) -> dict | None:
    """The commit the instance said it ran the last time it answered (from its root endpoint), with its date and author
    once they are known, and whether it runs it now (running: it answered in the last RUNNING_SECONDS) or last_seen is
    when it last answered. Never waits for git or GitHub: the page asks for this every 30 seconds, so it gets what is
    known and the rest comes later."""
    row = store.last_deployment()
    if not row:
        return None
    sha = row["git_commit"]
    info = known_commit(config.obp_api_source, config.obp_api_github_repo, sha)
    return {"git_commit": sha, "deployed_seen": row["first_seen"], "last_seen": row["last_seen"],
            "running": store.running_deployment() is not None,
            "commit_ts": info["ts"] if info else None, "author": info["author"] if info else None,
            "found_in": info["found_in"] if info else None}


def known_commit(source: str | None, repo: str, sha: str) -> dict | None:
    """The date, author and source (the checkout or the GitHub repository) of commit `sha`, as far as is known now, or
    None. A commit not looked up yet, or not found for a while, is looked up in the background."""
    lookup_key = (source, repo, sha)
    with _commit_lookups_lock:
        looked_up_at, found = _commit_lookups.get(lookup_key, (None, None))
        due = looked_up_at is None or (found is None and time.time() - looked_up_at > COMMIT_LOOKUP_RETRY_SECONDS)
        if due and lookup_key not in _commits_looked_up_now:
            _commits_looked_up_now.add(lookup_key)
            threading.Thread(target=_look_up_commit, args=(lookup_key,), name="commit-lookup", daemon=True).start()
    return found


def _look_up_commit(lookup_key: tuple[str | None, str, str]) -> None:
    """Find a commit's date and author in the checkout, else on GitHub, and keep what was found, even nothing."""
    source, repo, sha = lookup_key
    found = None
    try:
        if info := commit_info(source, sha):
            found = {**info, "found_in": "checkout"}
        elif info := github_commit_info(repo, sha):
            found = {**info, "found_in": repo}
    except Exception as e:  # kept as not found, so the lookup is tried again later and never stops the page
        logger.warning("Senti could not look up the date and author of commit %s: %s", sha[:12], e)
    finally:
        with _commit_lookups_lock:
            _commit_lookups[lookup_key] = (time.time(), found)
            _commits_looked_up_now.discard(lookup_key)


def environment_order(configs: list[Config]) -> dict[str, int]:
    """Each environment's place, from a developer's machine to production: as senti.toml lists them, else in the
    order the instances come."""
    setup = current_setup()
    names = [e.name for e in setup.environments] if setup else []
    for c in configs:
        if c.environment not in names:
            names.append(c.environment)
    return {name: i for i, name in enumerate(names)}


def instance_status(store: Store, config: Config, environments: dict[str, int] | None = None) -> dict:
    """For the grid of services and environments: which service and environment the instance belongs to, which commit
    it runs and how old it is, whether Senti is connected, how many problems stop it, and how many findings wait for
    review."""
    h = health(store, config)
    to_review = store.db.execute(
        "SELECT COUNT(*) FROM findings WHERE status = 'suggested' AND kind = 'finding' "  # the page's To review tab
        "AND COALESCE(fix_status, '') NOT IN ('queued', 'running', 'ready', 'staging', 'staged')").fetchone()[0]
    return {"name": config.name, "parent": config.parent, "obp_base_url": config.obp_base_url + config.monitoring_path,
            "service": config.service, "kind": config.kind, "environment": config.environment,
            "environment_rank": (environments or {}).get(config.environment, 0), "to_review": to_review,
            "commit": running_commit(store, config), "connected": h["connected"], "problems": len(h["problems"])}


_github: dict[tuple[str, str], dict | None] = {}


def github_commit_info(repo: str, sha: str) -> dict | None:
    """Date and author of commit `sha` from GitHub's public API, or None. Only for the commit an instance runs."""
    if not repo or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return None
    if (repo, sha) not in _github:
        request = urllib.request.Request(f"https://api.github.com/repos/{repo}/commits/{sha}",
                                         headers={"Accept": "application/vnd.github+json", "User-Agent": "Senti"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                author = json.load(response)["commit"]["author"]
            ts = int(datetime.fromisoformat(author["date"].replace("Z", "+00:00")).timestamp())
            _github[(repo, sha)] = {"ts": ts, "author": author["name"]}
        except urllib.error.HTTPError as e:
            if e.code not in (404, 422):
                return None  # rate limited or down: known_commit asks again later
            _github[(repo, sha)] = None
        except (OSError, ValueError, KeyError):
            return None
    return _github[(repo, sha)]


def overview(store: Store, config: Config) -> dict:
    end = now()
    start = end - OVERVIEW_HOURS * 3600
    c = coverage(store, config, start, end)
    last_poll = store.db.execute("SELECT MAX(ts) FROM polls WHERE ok = 1").fetchone()[0]
    return {
        "obp_base_url": config.obp_base_url,
        "window_hours": OVERVIEW_HOURS,
        "coverage": c,
        "deployment": c["deployments"][-1] if c["deployments"] else None,
        "commit": running_commit(store, config),
        "api_usage": api_usage(store, start, end, start - OVERVIEW_HOURS * 3600),
        "last_poll": last_poll,
        "now": end,
        "digest_size": config.digest_size,
        "max_per_week": config.max_per_week,
        "snooze_days": config.snooze_days,
        "secured": store.get_state("endpoints_secured"),
        "sweep": recheck.sweep_progress(config.name),
        "fix_unavailable": fixer.unavailable_reason(config),
        "fix_waiting": None if fixer.unavailable_reason(config) else fixer.waiting(config),
        "fix_focus": fixer.focused(),  # Focus on this instance: the instances the others' queues hold back for
        "fix_held_for": fixer.held_for_focus(config),  # set when this queue holds back for it now
        "fix_paused": fixer.paused(),  # Pause queue: what is running finishes, nothing more starts
        "fix_efficient": fixer.efficient(config),  # Apply efficient queue order: clusters by file, several staged at once
        "fix_queue_order": fixer.queue_order(config),  # the queued findings in the order they are fixed
        "fix_elsewhere": fixer.elsewhere(config),  # another instance's queue using the fix lock, which this one waits for
        "fix_busy": fixer.busy(config),  # what the queue's worker is doing now, so the page does not promise too much
        "setup_notice": env_setup_notice(),  # the .env-only setup is deprecated
        "obp_api_source": config.obp_api_source,  # for the git commands a staged fix is committed with
        "fix_budget_usd": config.fix_budget_usd,
        "build": build.status(config),
        "bug_classes": classes.counts(store),
    }


def activity(store: Store, config: Config) -> dict:
    """What the collector has been doing: each source's latest poll, and per-bucket counts for the last hours."""
    end = now()
    size = config.bucket_minutes * 60
    first_bucket = end - end % size - (OVERVIEW_HOURS * 3600 // size - 1) * size
    sources = []
    for r in store.db.execute(
        """SELECT p.source, p.ts, p.ok, p.fetched, p.new, p.gap, p.error,
                  (SELECT COUNT(*) FROM polls q WHERE q.source = p.source AND q.ts > :hour) AS polls_last_hour,
                  (SELECT COUNT(*) FROM polls q WHERE q.source = p.source AND q.ts > :hour AND q.ok = 0) AS failed_last_hour,
                  (SELECT MAX(ts) FROM polls q WHERE q.source = p.source AND q.ok = 1) AS last_ok
           FROM polls p JOIN (SELECT source, MAX(id) AS id FROM polls WHERE ts > :day GROUP BY source) l ON l.id = p.id
           ORDER BY p.source""",
        {"hour": end - 3600, "day": end - 86400},
    ):
        sources.append(dict(r))
    logs = dict(store.db.execute(
        "SELECT bucket_start, SUM(count) FROM observations WHERE bucket_start >= ? GROUP BY bucket_start", (first_bucket,)
    ))
    calls = dict(store.db.execute(
        "SELECT bucket_start, count FROM metric_buckets WHERE bucket_start >= ?", (first_bucket,)
    ))
    totals = store.db.execute(
        """SELECT (SELECT COALESCE(SUM(count), 0) FROM observations WHERE bucket_start >= :hour) AS log_lines_last_hour,
                  (SELECT COUNT(DISTINCT signature_id) FROM observations WHERE bucket_start >= :hour) AS signatures_last_hour,
                  (SELECT COUNT(*) FROM signatures WHERE first_seen >= :day) AS new_signatures_last_day,
                  (SELECT COUNT(*) FROM signatures) AS signatures_total""",
        {"hour": end - end % size - 3 * size, "day": end - 86400},
    ).fetchone()
    # The kinds of log message (signatures) seen for the first time in the last 24 hours
    new_signatures = [dict(r) for r in store.db.execute(
        """SELECT id, level, template, total_count, first_seen FROM signatures WHERE first_seen >= ?
           ORDER BY first_seen DESC LIMIT 50""", (end - 86400,))]
    return {
        "now": end,
        "poll_seconds": config.poll_seconds,
        "new_signatures": new_signatures,
        "bucket_minutes": config.bucket_minutes,
        "sources": sources,
        "buckets": [
            {"start": b, "log_lines": logs.get(b, 0), "api_calls": calls.get(b)}
            for b in range(first_bucket, end + 1, size)
        ],
        "totals": dict(totals),
    }


def analysis(store: Store, config: Config) -> dict:
    """The analyst: the run going now (with its latest steps), recent runs, the schedule, and what awaits it."""
    def run_info(r) -> dict:
        run = dict(r)
        run["findings_updated"] = store.db.execute(
            "SELECT COUNT(*) FROM findings WHERE updated_at >= ? AND updated_at <= ? AND kind = 'finding'",
            (run["started_at"], run["ended_at"] or now()),
        ).fetchone()[0]
        run["steps_total"] = store.db.execute(
            "SELECT COUNT(*) FROM analysis_steps WHERE run_id = ? AND kind != 'thinking'", (run["id"],)
        ).fetchone()[0]
        run["steps"] = [dict(s) for s in reversed(store.db.execute(
            "SELECT ts, kind, text FROM analysis_steps WHERE run_id = ? ORDER BY id DESC LIMIT ?", (run["id"], STEPS_SHOWN)
        ).fetchall())]
        return run

    runs = store.db.execute("SELECT * FROM analysis_runs ORDER BY id DESC LIMIT 6").fetchall()
    answered = store.db.execute(
        "SELECT id, ended_at FROM analysis_runs WHERE status = 'done' ORDER BY id DESC LIMIT 1").fetchone()
    end = now()
    start = end - OVERVIEW_HOURS * 3600
    waiting = [
        {k: r[k] for k in ("id", "level", "template", "endpoint", "window_count", "prev_count", "first_seen")}
        for r in signature_rows(store, start, end, start - OVERVIEW_HOURS * 3600, 200)
        if not r["findings"] and WORDS.search(r["template"])  # not separator lines like "====="
    ][:WAITING_SHOWN]
    return {
        "now": end,
        "interval_minutes": config.analyse_minutes,
        "budget_usd": config.analyse_budget_usd,
        "unavailable": store.get_state("analysis_unavailable"),
        "by_hand_unavailable": unavailable_reason(config, scheduled=False),
        "last_check": store.get_state("analysis_check"),
        "claude_check": store.get_state("claude_check"),
        "last_answered": dict(answered) if answered else None,
        "next_check": store.get_state("analysis_next"),
        "runs": [run_info(r) if i == 0 else dict(r) for i, r in enumerate(runs)],
        "waiting": waiting,
    }


def noticed_now(store: Store) -> dict:
    """What people noticed on the instance, newest first, and the analysis running now, if any: the Make observation
    page follows it until the analyst has answered."""
    run = store.db.execute("SELECT id, started_at, pid FROM analysis_runs WHERE status = 'running' "
                           "ORDER BY id DESC LIMIT 1").fetchone()
    running = None
    if run and pid_alive(run["pid"]):
        step = store.db.execute("SELECT text FROM analysis_steps WHERE run_id = ? AND kind != 'thinking' "
                                "ORDER BY id DESC LIMIT 1", (run["id"],)).fetchone()
        running = {"id": run["id"], "started_at": run["started_at"], "step": step["text"] if step else None}
    return {"observations": [dict(n) for n in store.noticed()], "running": running}


RATINGS = (*GRADES, "later", "dismissed")  # the buttons above the evidence


def code_findings(configs: list[Config], config: Config) -> dict:
    """The code findings of `config`'s service (held.py): which instance keeps them, the commit each instance of the service runs, and for each finding with a committed fix, whether each instance runs a commit that has it. Shown on every instance of the service."""
    home = held.code_home(configs, config.service)
    siblings = [c for c in configs if c.service == config.service]
    running = {}
    for c in siblings:
        store = Store(c.db_path)
        try:  # only the commit: its date and author are not shown here, so running_commit is not needed
            row = store.running_deployment()  # an instance that does not answer runs nothing
            running[c.name] = row["git_commit"] if row else None
        finally:
            store.close()
    store = Store(home.db_path)
    try:
        rows = [dict(f) for f in store.findings() if f["origin"] == held.CODE]
    finally:
        store.close()
    listed = []
    for f in rows:
        item = {k: f[k] for k in ("id", "key", "title", "category", "priority", "status", "fix_status")}
        sha = COMMIT_HASH.search(f["fix"] or "") if f["fix_status"] == "committed" else None
        # For each instance: True when the commit it runs has the fix, False when not, None when not known
        item["fix_on"] = {name: fixer.where_committed(home.obp_api_source, sha.group(0), commit)["running"]
                          for name, commit in running.items()} if sha and home.obp_api_source else {}
        listed.append(item)
    return {"service": config.service, "home": home.name, "here": home.name == config.name,
            "instances": [{"name": c.name, "environment": c.environment, "commit": running[c.name]} for c in siblings],
            "findings": listed}


def findings(store: Store, config: Config) -> list[dict]:
    first_suggested = dict(store.db.execute("SELECT finding_id, MIN(ts) FROM suggestions GROUP BY finding_id"))
    latest_feedback = {
        r["finding_id"]: {"ts": r["ts"], "verdict": r["verdict"], "comment": r["comment"]}
        for r in store.db.execute(
            "SELECT f.* FROM feedback f JOIN (SELECT finding_id, MAX(id) AS id FROM feedback GROUP BY finding_id) l "
            "ON l.id = f.id"
        )
    }
    # The latest rating a person gave each finding (Relevant ... Dismiss), shown as the pressed button
    marks = ",".join("?" * len(RATINGS))
    rating = dict(store.db.execute(
        f"SELECT f.finding_id, f.verdict FROM feedback f JOIN (SELECT finding_id, MAX(id) AS id FROM feedback "
        f"WHERE verdict IN ({marks}) AND from_sentinel = 0 GROUP BY finding_id) l ON l.id = f.id", RATINGS))
    to_fix = set(fixer.rated_to_fix(store))
    # What is staged in the person's checkout, for a fix waiting there: Stage and Unstage follow it
    cached = set(fixer.git(config.obp_api_source, "diff", "--cached", "--name-only").splitlines()) \
        if config.obp_api_source and any(f["fix_status"] == "staged" for f in store.findings()) else set()
    running = row["git_commit"] if (row := store.running_deployment()) else None  # none when it does not answer
    noticed: dict[int, list[dict]] = {}  # what people noticed (Make observation), by the finding it led to
    for n in store.db.execute("SELECT id, ts, text, attachment_name, finding_id FROM noticed "
                              "WHERE finding_id IS NOT NULL ORDER BY id"):
        noticed.setdefault(n["finding_id"], []).append({k: n[k] for k in ("id", "ts", "text", "attachment_name")})
    claimed = signal_channels.claims()  # what other Sentis are working on: a warning on the finding, nothing more
    asked = signal_channels.asks()  # messages with other Sentis about a finding (Ask Linked Sentis), shown on it
    weights = store.weights()  # the Settings page's, as the priorities were worked out with them
    endpoints_of = kind_of(config.kind).endpoints  # only kinds that know their endpoints (OBP-API) have it
    result = []
    for f in store.findings(every_kind=True):  # with the feature requests' and observations' rows (step 2 shows them)
        item = dict(f)
        # How its priority was worked out, for the popup on the priority; feature requests and observations have none
        item["priority_worked"] = priority_parts_of_row(f, weights) if f["kind"] == "finding" else None
        if item["priority_worked"]:  # the number shown is the one the popup works out, even if the row is stale
            item["priority"] = item["priority_worked"]["priority"]
        item["files"] = json.loads(item["files"])
        item["iso_control_name"] = ISO_NAMES.get(item.get("iso_control"))  # for the line linking to the ISO 27001 page
        item["signature_ids"] = json.loads(item["signature_ids"])
        item["history"] = json.loads(item["history"]) if item.get("history") else None
        item["source"] = source_of(f["key"], f["origin"])  # where it came from: the page's From filter
        if item.get("trace_status") == "running" and not history.is_running(config.name, f["id"]):
            item["trace_status"] = "failed"  # Senti stopped while judging
        if item.get("recheck_status") == "running" and not recheck.is_running(config.name, f["id"]):
            item["recheck_status"] = "failed"  # Senti stopped while looking
        elif item.get("recheck_status") == "running":
            item["recheck_progress"] = recheck.progress(config.name, f["id"])
        if item.get("reply_status") == "running":
            if (shown := replies.progress(config.name, f["id"])) is None:
                item["reply_status"] = "failed"  # Senti stopped while answering
            item["reply_progress"] = shown
        if item.get("fix_status") == "running":
            item["fix_progress"] = fixer.progress(config.name, f["id"])
        item["fix_files"] = json.loads(item["fix_files"]) if item.get("fix_files") else None
        if item.get("fix_status") == "staged":
            item["fix_index"] = fixer.index_state(item["fix_files"] or [], cached)
        if item.get("fix_status") == "committed" and config.obp_api_source \
                and (sha := COMMIT_HASH.match(item.get("fix") or "")):
            item["fix_now"] = fixer.where_committed(config.obp_api_source, sha.group(0), running)  # pushed, running
        item["fix_not_staged"] = fixer.not_staged(item.get("fix_status"), item.get("fix"))  # built, not staged
        item.pop("fix_patch", None)  # kept for Discard, not shown
        if item.get("fix_by_hand"):  # the script for the person to run, and where Senti saved it
            item["by_hand_path"] = fixer.by_hand_path(config, "finding", f["id"])
        item["first_suggested"] = first_suggested.get(f["id"])
        item["noticed"] = noticed.get(f["id"], [])
        item["comments"] = fixer.comments_of(store, f["id"])  # what people wrote; Fix this follows them
        item["exchanges"] = fixer.exchanges_of(store, f["id"])  # each comment with Senti's answer (Ask Linked Sentis sends them)
        # The OBP-API endpoints it is about, by verb and full path, with links to their resource docs in API Explorer II
        item["endpoints"] = endpoints_of(config.obp_api_source, item, config.api_explorer_url) if endpoints_of else []
        item["feedback"] = latest_feedback.get(f["id"])
        item["rating"] = rating.get(f["id"])
        item["to_fix"] = f["id"] in to_fix  # Fix all <its rating> would queue it
        item["evidence_commits"] = {
            sha: info for sha in set(COMMIT_HASH.findall(item["evidence"] or ""))
            if (info := commit_info(config.obp_api_source, sha))
        }
        item["peer_claim"] = signal_channels.claim_on(item, config.service, claimed) if claimed else None
        item["peer_asks"] = signal_channels.asks_on(item, config.service, asked) if asked else []
        result.append(item)
    return placed_items(store, config, result)


# Where a feature request is on the board: Done once committed (or found done already), else where its build puts it,
# as a finding's fix does: To review, Queued, Being fixed or To commit
FEATURE_DONE = "fixed"


def placed_items(store: Store, config: Config, result: list[dict]) -> list[dict]:
    """The feature requests' and observations' rows among `result`, with what the page shows of them (the request and
    where its build is; the observation and the analyst's answer) and their place on the board."""
    if not any(item["kind"] != "finding" for item in result):
        return result
    requests = {r["id"]: r for r in wanted.requests(config)} if any(i["kind"] == "feature" for i in result) else {}
    observed = {n["id"]: dict(n) for n in store.noticed(limit=100_000)}
    for item in result:
        if item["kind"] == "feature" and (request := requests.get(item["id"])):
            item["request"] = request
            item["guard"] = request["guard"]  # Hide guards against future bugs hides it
            # Snoozed, it stays put until it comes back, unless it is being built or waits to be committed
            snoozed = item["status"] == "later" and request["state"] not in ("building", "waiting")
            if not snoozed:
                item["status"] = FEATURE_DONE if request["state"] == "done" else "suggested"
            # Its build, in a finding's fields: the page's Fix this, To commit panel and buttons show and act on it
            item.update(fix_status=None if snoozed else request["fix_status"], fix=request["fix"], fix_at=request["fix_at"],
                        fix_message=request["fix_message"] or request["text"].splitlines()[0],
                        fix_files=request["fix_files"], fix_index=request.get("index"),
                        fix_by_hand=request.get("fix_by_hand"), by_hand_path=request.get("by_hand_path"),
                        fix_tests=request["tests"], fix_progress=request.get("progress"),
                        fix_front=request["fix_front"],
                        fix_not_staged=None if snoozed else fixer.not_staged(request["fix_status"], request["fix"]))
        elif item["kind"] == "observation" and (seen := observed.get(item["id"])):
            item["observation"] = seen
            # Done once the analyst looked into it, unless the person rated, skipped or fixed it themselves
            if seen["answered_at"] and item["status"] == "suggested" and not item.get("fix_status"):
                item["status"] = "acted"
    return result


def instance_page(config: Config, page_name: str = "findings", rest: str = "") -> str:
    """The address of one of an instance's pages (INSTANCE_PAGES), as addresses.js makes it."""
    return f"/service/{quote(config.service, safe='')}/instance/{quote(config.name, safe='')}/{page_name}{rest}"


def make_handler(configs: list[Config], allowed_hosts: set[str], analysts: dict[str, Analyst] | None = None,
                 scanner: Scanner | None = None):
    """One page for all instances; each API call names its instance with `?instance=` (default: the first).

    `analysts` (by instance name) run analyses asked for on the page; pass the scheduled ones so stopping
    Senti stops them too.
    """
    # The pages are read on each request, so a change to one shows on a reload, without a restart
    def page(name: str) -> bytes:
        return files("senti").joinpath(name).read_bytes()

    by_name = {c.name: c for c in configs}
    analysts = {c.name: (analysts or {}).get(c.name) or Analyst(c) for c in configs}
    scanner = scanner or Scanner(configs)  # Go and Stop are kept in its database; it scans where it was started
    claude_checking = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "Senti"

        def log_message(self, fmt, *args):
            logger.debug("%s %s", self.address_string(), fmt % args)

        def do_GET(self):
            self._timed(self._get)

        def do_POST(self):
            self._timed(self._post)

        def _timed(self, answer) -> None:
            """Answer the request, and say so in the log when that took long enough for the page to feel slow."""
            started = time.monotonic()
            try:
                answer()
            except Exception as e:  # answered as an error the page can show, with the details in the log
                logger.exception("Senti's page could not answer %s %s", self.command, urlsplit(self.path).path)
                try:
                    self._json(HTTPStatus.INTERNAL_SERVER_ERROR,
                               {"error": f"Senti could not answer, because of an error ({type(e).__name__}: {e}). "
                                         f"Senti's log has the details."})
                except Exception:  # the answer had already started, or the browser went away: the log has it
                    pass
            finally:
                took = time.monotonic() - started
                if took >= SLOW_REQUEST_SECONDS:
                    logger.warning("Senti's page waited %.1f seconds for the answer to %s %s.", took, self.command,
                                   urlsplit(self.path).path)

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            try:
                self._write(status, body, content_type)
            except (BrokenPipeError, ConnectionResetError):
                # The browser went away first (a reload, or the page closed): nobody is left to answer
                logger.debug("%s closed the connection before the answer to %s", self.address_string(), self.path)

        def _write(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' "
                "https://fonts.googleapis.com; font-src https://fonts.gstatic.com; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)  # NOSONAR — Senti's own pages by fixed name, or text already escaped

        def _json(self, status: int, value) -> None:
            self._send(status, json.dumps(value).encode(), "application/json")

        def _trusted(self) -> bool:
            if self.headers.get("Host", "") not in allowed_hosts:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin.split("://", 1)[-1] in allowed_hosts

        def _instance(self) -> Config | None:
            """The instance this request is about, or None (and a 404 sent) if there is no such instance."""
            names = parse_qs(urlsplit(self.path).query).get("instance")
            config = by_name.get(names[0]) if names else configs[0]
            if config is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "No such instance"})
            return config

        def _redirect(self, location: str) -> None:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _not_found_page(self, text: str) -> None:
            body = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Senti</title></head><body>'
                    f'<p>{html.escape(text)}</p><p><a href="/">See the services Senti watches</a></p></body></html>')
            self._send(HTTPStatus.NOT_FOUND, body.encode(), "text/html; charset=utf-8")

        def _instance_page(self, service_part: str, instance_part: str, page_name: str | None,
                           finding_part: str | None) -> None:
            """One of an instance's pages (INSTANCE_PAGES). An address naming the wrong service for the instance, or
            no page, goes to the right address; an unknown instance or page is not found."""
            config = by_name.get(unquote(instance_part))
            if config is None:
                return self._not_found_page(f"Senti watches no instance called {unquote(instance_part)}.")
            if page_name is not None and (page_name not in INSTANCE_PAGES or (finding_part and page_name != "findings")):
                return self._not_found_page(f"An instance has no page called {page_name}.")
            rest = f"/{finding_part}" if finding_part else ""
            if page_name is None or unquote(service_part) != config.service:
                return self._redirect(instance_page(config, page_name or "findings", rest))
            self._send(HTTPStatus.OK, page(INSTANCE_PAGES[page_name]), "text/html; charset=utf-8")

        def _service_page(self, service_part: str, page_name: str | None) -> None:
            """One of a service's pages (SERVICE_PAGES); the service's address alone goes to its first instance."""
            service_name = unquote(service_part)
            mine = [c for c in configs if c.service == service_name]
            if not mine:
                return self._not_found_page(f"Senti watches no service called {service_name}.")
            if page_name is None:
                return self._redirect(instance_page(mine[0]))
            if page_name not in SERVICE_PAGES:
                return self._not_found_page(f"A service has no page called {page_name}.")
            self._send(HTTPStatus.OK, page(SERVICE_PAGES[page_name]), "text/html; charset=utf-8")

        def _with_store(self, config: Config, fn):
            store = Store(config.db_path)
            try:
                return fn(store)
            finally:
                store.close()

        def _get(self):
            # The probes come before the Host check: a Kubernetes probe or a monitor names the pod's address, not one
            # the page is served at. They read nothing but check results, so they are safe to answer to anyone.
            if probe := probes.answer(urlsplit(self.path).path, self.headers.get("Accept"), configs):
                return self._send(*probe)
            if not self._trusted():
                return self._json(HTTPStatus.FORBIDDEN, {"error": "Unexpected Host or Origin"})
            path = urlsplit(self.path).path
            # Senti's address alone opens the grid of services and their instances; with only one instance there is
            # nothing to choose, so it opens that instance's findings. A browser keeps an old link's #local/57 across
            # the redirect, and the grid opens its new address.
            if path == "/":
                return self._redirect(instance_page(configs[0]) if len(configs) == 1 else "/grid")
            if path == "/grid":  # the grid: a row per service, a column per environment, its instances in each cell
                return self._send(HTTPStatus.OK, page("ui.html"), "text/html; charset=utf-8")
            if path == "/addresses.js":  # every page's addresses (INSTANCE_PAGES), shared by all the pages
                return self._send(HTTPStatus.OK, page("addresses.js"), "text/javascript; charset=utf-8")
            if path == "/changes":  # every checkout's changes; one service's are at /service/<service>/changes
                return self._send(HTTPStatus.OK, page("changes.html"), "text/html; charset=utf-8")
            if found := INSTANCE_PAGE_PATH.match(path):
                return self._instance_page(*found.groups())
            if found := SERVICE_PAGE_PATH.match(path):
                return self._service_page(*found.groups())
            if path == "/help":
                return self._send(HTTPStatus.OK, page("help.html"), "text/html; charset=utf-8")
            if path == "/fixed":
                return self._send(HTTPStatus.OK, page("fixed.html"), "text/html; charset=utf-8")
            if path == "/setup":
                return self._send(HTTPStatus.OK, page("setup.html"), "text/html; charset=utf-8")
            if path == "/peek.js":  # the quick look at a file's changes, shared by the Changes page and a finding's Related files
                return self._send(HTTPStatus.OK, page("peek.js"), "text/javascript; charset=utf-8")
            if path == "/settings":
                return self._send(HTTPStatus.OK, page("settings.html"), "text/html; charset=utf-8")
            if path == GOALS_PATH:
                if config := self._instance():
                    self._json(HTTPStatus.OK, {"goals": goals.view(config),
                                               "unavailable": unavailable_reason(config, scheduled=False),
                                               "step_hours": goals.STEP_SECONDS // 3600})
                return
            if path == RESILIENCE_PATH:
                if config := self._instance():
                    self._json(HTTPStatus.OK, resilience.view(configs, config))
                return
            if path == ISO27001_PATH:
                if config := self._instance():
                    self._json(HTTPStatus.OK, iso27001.view(configs, config))
                return
            if path == "/peer":  # one other Senti: what it is doing, and messages to and from it
                return self._send(HTTPStatus.OK, page("peer.html"), "text/html; charset=utf-8")
            if path == WANTED_PATH:  # the instance's feature requests
                if config := self._instance():
                    self._json(HTTPStatus.OK, {"requests": wanted.requests(config),
                                               "unavailable": fixer.unavailable_reason(config) or unavailable_reason(config, scheduled=False),
                                               "waiting": None if fixer.unavailable_reason(config) else fixer.waiting(config),
                                               "paused": fixer.paused()})
                return
            if path == NOTICED_PATH:  # what people noticed on the instance, and what the analyst made of it
                if config := self._instance():
                    self._json(HTTPStatus.OK, self._with_store(config, noticed_now))
                return
            if path == "/api/fix-queue/active":  # which instance's queue is working now, for the grid; Pause queue
                return self._json(HTTPStatus.OK, {"active": fixer.active(), "paused": fixer.paused(), "focus": fixer.focused()})
            if path == "/api/sonar-figures":  # SonarCloud's figures for each service's code, by service
                return self._json(HTTPStatus.OK, sonar.all_figures(configs))
            if path == "/api/commits":  # the checkouts to commit in, and how many files each has changed
                return self._json(HTTPStatus.OK, commit_checkouts(configs))
            if path == "/api/commits/diff":  # one changed file's changes, for the panel beside the groups
                if checkout := self._checkout():
                    query = parse_qs(urlsplit(self.path).query)
                    paths, context = query.get("path"), query.get("context", ["3"])[0]
                    # More context (Explain the Diff) is one fixed amount: the page asks for it, not for any number
                    lines = commits.EXPLAIN_CONTEXT_LINES if context == str(commits.EXPLAIN_CONTEXT_LINES) else 3
                    try:
                        self._json(HTTPStatus.OK, commits.file_diff(checkout.source, paths[0] if paths else None, lines))
                    except ValueError as e:
                        self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
                return
            if path == "/api/commits/state":
                if checkout := self._checkout():
                    try:
                        self._json(HTTPStatus.OK, commits.state(checkout))
                    except ValueError as e:
                        self._json(HTTPStatus.CONFLICT, {"error": str(e)})
                return
            if path == "/api/setup":
                return self._json(HTTPStatus.OK, setup_page.status(configs, self._with_store))
            if path == "/api/signal":  # other Sentis: this one's user ID there, and what each peer is working on
                return self._json(HTTPStatus.OK, signal_channels.page_status())
            if path == "/api/signal/peer":  # one peer's Senti, for its page
                user_ids = parse_qs(urlsplit(self.path).query).get("user_id")
                found = signal_channels.peer_page(user_ids[0]) if user_ids else None
                if found is None:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "No such peer in senti.toml"})
                return self._json(HTTPStatus.OK, found)
            if path == "/api/help":
                return self._json(HTTPStatus.OK, help_text(configs))
            if path == "/api/instances":
                environments = environment_order(configs)
                return self._json(HTTPStatus.OK, [self._with_store(c, lambda s, c=c: instance_status(s, c, environments))
                                                  for c in configs])
            if path == "/api/scoring":  # how much each part of a finding counts towards its priority (Settings)
                return self._json(HTTPStatus.OK, scoring.page_data(configs))
            if path == "/api/focus":  # what the person wants Senti to focus on, by service
                return self._json(HTTPStatus.OK, {"focus": focus.all_of(configs), "max_length": focus.MAX_LENGTH})
            if path == "/api/preferences":  # learned from the responses on every instance of this one's kind
                if config := self._instance():
                    self._json(HTTPStatus.OK, {**preferences.learn(configs, config.kind),
                                               "high_impact": preferences.HIGH_IMPACT})
                return
            if path == "/api/source":  # the source review is shared by all instances
                reviews = Reviews(configs[0].source_db_path)
                try:
                    return self._json(HTTPStatus.OK, {**progress(configs, reviews), "scanner": scanner.status()})
                finally:
                    reviews.close()
            if path == "/api/sonar-settings":  # the suggested SonarCloud settings for the instance's project
                if config := self._instance():
                    try:
                        self._json(HTTPStatus.OK, sonar.settings(config) or {})
                    except (httpx.HTTPError, KeyError, ValueError) as e:
                        self._json(HTTPStatus.BAD_GATEWAY, {"error": f"Could not read SonarCloud: {e}"})
                return
            if path == SONAR_SCAN_PATH:  # the latest Scan for Focus, or {} if there has been none
                if config := self._instance():
                    self._json(HTTPStatus.OK, sonar.scan_progress(configs, config) or {})
                return
            if log := FIX_LOG_PATH.match(path):
                if config := self._instance():
                    if self._kind(config, int(log.group(1))) == "feature":  # what Claude did building it
                        return self._json(HTTPStatus.OK, wanted.log_of(config, int(log.group(1))))
                    self._json(HTTPStatus.OK, self._with_store(config, lambda s: fixer.log_of(s, int(log.group(1)))))
                return
            if lines := LINES_PATH.match(path):
                if config := self._instance():
                    def read(store: Store):
                        row = store.db.execute("SELECT evidence, files FROM findings WHERE id = ?",
                                               (int(lines.group(1)),)).fetchone()
                        if row is None:
                            return None
                        return code_lines.lines_of(config.obp_api_source,
                                                   {"evidence": row["evidence"], "files": json.loads(row["files"])})
                    found = self._with_store(config, read)
                    if found is None:
                        return self._json(HTTPStatus.NOT_FOUND, {"error": "No such finding"})
                    self._json(HTTPStatus.OK, found)
                return
            if path == "/api/code-findings":  # the service's code findings, shown on every instance of it
                if config := self._instance():
                    self._json(HTTPStatus.OK, code_findings(configs, config))
                return
            views = {"/api/overview": overview, "/api/activity": activity, "/api/analysis": analysis,
                     "/api/findings": findings, "/api/health": health}
            if path not in views:
                return self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            if config := self._instance():
                result = self._with_store(config, lambda s: views[path](s, config))
                if path == "/api/findings":  # the order to show them in: what the person acts on first
                    learned = preferences.learn(configs, config.kind)
                    result = [{**f, "rank": preferences.rank(f, learned)} for f in result]
                self._json(HTTPStatus.OK, result)

        def _post(self):
            if not self._trusted():
                return self._json(HTTPStatus.FORBIDDEN, {"error": "Unexpected Host or Origin"})
            # A JSON body cannot be sent cross-site without a CORS preflight, which this server never answers
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send application/json"})
            path = urlsplit(self.path).path
            if action := COMMITS_POST_PATH.match(path):
                return self._commits(action.group(1))
            if path == NOTICED_PATH:
                return self._add_noticed()
            if path == WANTED_PATH:
                return self._add_wanted()
            if edited := WANTED_TEXT_PATH.match(path):
                if (config := self._instance()) and (body := self._body(NOTICED_BODY_BYTES)) is not None:
                    try:
                        self._json(HTTPStatus.OK, wanted.edit(config, int(edited.group(1)), body.get("text")))
                    except ValueError as e:
                        self._json(HTTPStatus.CONFLICT, {"error": str(e)})
                return
            if path == "/api/source/scanner":
                return self._turn_scanner()
            if path == CLAUDE_CHECK_PATH:
                return self._check_claude()
            if path == "/api/signal/register":  # Register this Senti: its own client on the Signal channels' OBP-API
                signal = signal_channels.settings()
                if signal is None:
                    return self._json(HTTPStatus.CONFLICT, {"error": "There is no [signal] section in senti.toml"})
                try:
                    return self._json(HTTPStatus.OK, {"me": signal_channels.register(signal)})
                except (signal_channels.SignalError, httpx.HTTPError, OSError, KeyError, ValueError) as e:
                    return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            if path == "/api/signal/message":  # a person's message to one peer's Senti
                body = self._body()
                if body is None:
                    return
                try:
                    return self._json(HTTPStatus.OK, signal_channels.send_note(str(body.get("user_id", "")), str(body.get("text", "")),
                                                                               about=body.get("about")))
                except (signal_channels.SignalError, httpx.HTTPError) as e:
                    return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            if path == "/api/signal/check":  # read and send now, rather than at the next round
                result = signal_channels.check(configs, force=True)
                return self._json(HTTPStatus.CONFLICT if result.get("error") else HTTPStatus.OK, result)
            if path == "/api/focus":
                return self._save_focus()
            if path == MAY_CHANGE_PATH:  # Always allow: let Fix this change a folder or file of the instance's service
                if (config := self._instance()) is None or (body := self._body()) is None:
                    return
                item = str(body.get("path") or "")
                try:
                    allowed = model.add_may_change(model.setup_path(), config.service, item)
                except model.SetupError as e:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return self._json(HTTPStatus.OK, {"may_change": list(allowed), "said":
                    f"From the next fix on, Senti may change {item.strip().rstrip('/')} in {config.service}: senti.toml now says "
                    f"may_change = [{', '.join(allowed)}]. A fix already made stays as it is."})
            if path == "/api/scoring":
                if (body := self._body()) is None:
                    return
                try:
                    scoring.save(configs, body.get("weights"))
                except ValueError as e:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return self._json(HTTPStatus.OK, scoring.page_data(configs))
            if path == "/api/preferences/forget":
                if config := self._instance():
                    preferences.forget(configs, config.kind)
                    self._json(HTTPStatus.OK, {**preferences.learn(configs, config.kind),
                                               "high_impact": preferences.HIGH_IMPACT})
                return
            if trace := TRACE_PATH.match(path):
                if config := self._instance():
                    try:
                        return self._json(HTTPStatus.OK, history.trace(config, int(trace.group(1))))
                    except ValueError as e:
                        return self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
                return
            if path == ADDRESS_PATH:
                return self._address_issue()
            if action := ITEM_ACTION_PATH.match(path):
                return self._item_action(action.group(1), int(action.group(2)), action.group(3))
            if path == GOALS_PATH or GOAL_ACTION_PATH.match(path):
                return self._goal_action(path)
            if path == PROBE_PATH:
                if config := self._instance():
                    kept = resilience.owner(configs, config)
                    if reason := resilience.probe_unavailable(kept):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    return self._json(HTTPStatus.OK, resilience.queue_probe(kept))
                return
            if path == COVERAGE_PATH:
                if config := self._instance():
                    kept = resilience.owner(configs, config)
                    if reason := covered.unavailable(kept):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    return self._json(HTTPStatus.OK, covered.queue(kept))
                return
            if path == FIX_BUILD_PATH:
                if config := self._instance():
                    if reason := fixer.unavailable_reason(config) or unavailable_reason(config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    try:
                        return self._json(HTTPStatus.OK, fixer.fix_the_build(config))
                    except ValueError as e:
                        return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
                    except httpx.HTTPError as e:
                        return self._json(HTTPStatus.BAD_GATEWAY, {"error": f"Could not read the build from GitHub: {e}"})
                return
            if path == FIX_RATED_PATH:
                if config := self._instance():
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(min(length, MAX_BODY_BYTES)) or b"{}")
                        rating, tests, source = body.get("rating"), body.get("tests", True), body.get("source")
                    except (json.JSONDecodeError, AttributeError):
                        rating, tests, source = None, True, None
                    if source is not None and source not in SOURCES:
                        return self._json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown source: say one of {', '.join(SOURCES)}."})
                    if rating not in fixer.RATED and not (rating is None and source):  # no rating: Fix all from
                        return self._json(HTTPStatus.BAD_REQUEST,
                                          {"error": "Say which rating to fix (relevant, important or urgent), or which source."})
                    if not isinstance(tests, bool):
                        return self._json(HTTPStatus.BAD_REQUEST, {"error": "tests must be true or false."})
                    if reason := fixer.unavailable_reason(config) or unavailable_reason(config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    return self._json(HTTPStatus.OK, fixer.queue_rated(config, rating, tests, source))
                return
            if pause := QUEUE_PAUSE_PATH.match(path):
                if config := self._instance():
                    return self._json(HTTPStatus.OK, fixer.pause() if pause.group(1) == "pause" else fixer.unpause(config))
                return
            if path == QUEUE_FOCUS_SERVICE_PATH:  # the grid's Focus: {"service", "on"}, all of the service's instances
                if (body := self._body()) is None:
                    return
                try:
                    return self._json(HTTPStatus.OK, fixer.focus_service(configs, str(body.get("service") or ""), body.get("on") is True))
                except ValueError as e:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
            if path == QUEUE_FOCUS_PATH:  # {"on": true}: focus Senti on this instance; false: on none
                if (config := self._instance()) and (body := self._body()) is not None:
                    return self._json(HTTPStatus.OK, fixer.focus_on(config, body.get("on") is True))
                return
            if path == QUEUE_ORDER_PATH:
                if config := self._instance():
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(min(length, MAX_BODY_BYTES)) or b"{}")
                    except json.JSONDecodeError:
                        return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                    return self._json(HTTPStatus.OK, fixer.set_efficient(config, isinstance(body, dict) and body.get("efficient") is True))
                return
            if path == QUEUE_TESTS_PATH:
                if config := self._instance():
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(min(length, MAX_BODY_BYTES)) or b"{}")
                    except json.JSONDecodeError:
                        return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                    tests = not (isinstance(body, dict) and body.get("tests") is False)
                    return self._json(HTTPStatus.OK, fixer.set_queued_tests(config, tests))
                return
            if path == SWEEP_PATH:
                if config := self._instance():
                    if reason := unavailable_reason(config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    return self._json(HTTPStatus.OK, recheck.sweep(config))
                return
            if path == RECHECK_STATES_PATH:  # Recheck states: the findings and fixes against git and SonarCloud
                if config := self._instance():
                    return self._json(HTTPStatus.OK, states.recheck(configs, config))
                return
            if path == SONAR_SCAN_PATH:  # Scan for Focus: read SonarCloud now, in the background
                if config := self._instance():
                    try:
                        return self._json(HTTPStatus.OK, sonar.scan(configs, config))
                    except ValueError as e:
                        return self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
                return
            if again := RECHECK_PATH.match(path):
                if config := self._instance():
                    if reason := unavailable_reason(config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    try:
                        return self._json(HTTPStatus.OK, recheck.recheck(config, int(again.group(1))))
                    except ValueError as e:
                        return self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
                return
            if undo := UNDO_PATH.match(path):
                if config := self._instance():
                    def take_back(store: Store):
                        verdict = store.undo_feedback(int(undo.group(1)))
                        store.commit()
                        preferences.clear()
                        return verdict
                    try:
                        return self._json(HTTPStatus.OK, {"undone": self._with_store(config, take_back)})
                    except ValueError as e:
                        return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
                return
            if action := FIX_ACTION_PATH.match(path):
                if config := self._instance():
                    if action.group(2) == "unqueue":  # Remove from queue: needs no Claude, so it always works
                        finding_id = int(action.group(1))
                        try:
                            if self._kind(config, finding_id) == "feature":
                                return self._json(HTTPStatus.OK, wanted.unqueue(config, finding_id))
                            return self._json(HTTPStatus.OK, fixer.unqueue(config, finding_id))
                        except ValueError as e:
                            return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
                    if reason := fixer.unavailable_reason(config):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    act = {"stage": fixer.stage, "unstage": fixer.unstage, "commit": fixer.commit,
                           "discard": fixer.take_back, "front": fixer.to_front}[action.group(2)]
                    finding_id = int(action.group(1))
                    if self._kind(config, finding_id) == "feature":  # a feature request: the same, on its build
                        act = {"stage": wanted.stage, "unstage": wanted.unstage, "commit": wanted.commit,
                               "discard": wanted.take_back, "front": wanted.to_front}[action.group(2)]
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(min(length, MAX_BODY_BYTES)) or b"{}")
                    except json.JSONDecodeError:
                        body = {}
                    message = body.get("message") if isinstance(body, dict) else None
                    if message is not None and not isinstance(message, str):
                        return self._json(HTTPStatus.BAD_REQUEST, {"error": "message must be text."})
                    try:
                        if action.group(2) == "commit":
                            return self._json(HTTPStatus.OK, act(config, finding_id, message))
                        return self._json(HTTPStatus.OK, act(config, finding_id))
                    except ValueError as e:
                        return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
                return
            if allow := ALLOW_AND_FIX_PATH.match(path):  # Allow and fix again: may_change, then the fix at the front
                if (config := self._instance()) is None or (body := self._body()) is None:
                    return
                item_id, paths = int(allow.group(1)), body.get("paths")
                if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "Say which folders or files Senti may change, as paths."})
                try:
                    for item in paths:
                        allowed = model.add_may_change(model.setup_path(), config.service, item)
                except model.SetupError as e:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                tests = body.get("tests") is not False
                try:
                    queued = (wanted.build_it(config, item_id, tests, first=True) if self._kind(config, item_id) == "feature"
                              else fixer.queue(config, item_id, tests, first=True))
                except ValueError as e:
                    return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
                return self._json(HTTPStatus.OK, {**queued, "may_change": list(allowed)})
            if fix := FIX_PATH.match(path):
                if config := self._instance():
                    if reason := fixer.unavailable_reason(config) or unavailable_reason(config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(min(length, MAX_BODY_BYTES)) or b"{}")
                        tests = not (isinstance(body, dict) and body.get("tests") is False)  # Fix this without tests
                        if self._kind(config, int(fix.group(1))) == "feature":  # a feature request: build it
                            return self._json(HTTPStatus.OK, wanted.build_it(config, int(fix.group(1)), tests))
                        return self._json(HTTPStatus.OK, fixer.queue(config, int(fix.group(1)), tests))
                    except json.JSONDecodeError:
                        return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                    except ValueError as e:
                        return self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
                return
            match = FEEDBACK_PATH.match(path)
            if path != "/api/analysis/run" and not match:
                return self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            config = self._instance()
            if not config:
                return
            if not match:
                return self._run_analysis(config)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            verdict = body.get("verdict")
            comment = (body.get("comment") or "").strip() or None
            if verdict not in (*VERDICTS, COMMENT):
                return self._json(HTTPStatus.BAD_REQUEST,
                                  {"error": f"verdict must be one of {', '.join((*VERDICTS, COMMENT))}"})
            if verdict == COMMENT and not comment:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "The comment is empty"})

            kind = self._kind(config, int(match.group(1)))
            if kind == "feature" and verdict == "dismissed":  # Dismiss on a feature request removes it
                try:
                    return self._json(HTTPStatus.OK, {"ok": True, **wanted.remove(config, int(match.group(1)))})
                except ValueError as e:
                    return self._json(HTTPStatus.CONFLICT, {"error": str(e)})

            def record(store: Store):
                store.add_feedback(int(match.group(1)), verdict, comment, config.snooze_days)
                store.commit()
                preferences.clear()
                top_up(store, config)  # a finding that leaves To review is replaced at once

            try:
                self._with_store(config, record)
            except ValueError as e:
                return self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
            if kind == "feature" and verdict == "urgent":  # Urgent: built next
                try:
                    return self._json(HTTPStatus.OK, {"ok": True, **wanted.build_it(config, int(match.group(1)), first=True)})
                except ValueError as e:
                    return self._json(HTTPStatus.OK, {"ok": True, "not_queued": str(e)})
            if kind == "feature" and verdict != COMMENT:  # a feature request's other ratings: recorded
                return self._json(HTTPStatus.OK, {"ok": True})
            if verdict == COMMENT:  # the agent answers it, and may act on it (never on a feature request; Fix this follows it)
                if reason := unavailable_reason(config, scheduled=False):
                    return self._json(HTTPStatus.OK, {"ok": True, "not_answered": reason})
                return self._json(HTTPStatus.OK, {"ok": True, **replies.start(config, int(match.group(1)))})
            if verdict != "urgent":
                return self._json(HTTPStatus.OK, {"ok": True})
            # Urgent: Fix this, at the head of the queue, when Claude Code can fix it here
            if reason := fixer.unavailable_reason(config) or unavailable_reason(config, scheduled=False):
                return self._json(HTTPStatus.OK, {"ok": True, "not_queued": reason})
            self._json(HTTPStatus.OK, {"ok": True, **fixer.queue(config, int(match.group(1)), first=True)})

        def _kind(self, config: Config, finding_id: int) -> str:
            """What the finding is: finding, feature (a feature request or goal step) or observation."""
            def read(store: Store):
                row = store.db.execute("SELECT kind FROM findings WHERE id = ?", (finding_id,)).fetchone()
                return row["kind"] if row else "finding"
            return self._with_store(config, read)

        def _checkout(self) -> commits.Checkout | None:
            """The checkout of the service named with `?service=`, or None (and a 404 sent) if it has none."""
            names = parse_qs(urlsplit(self.path).query).get("service")
            checkout = commits.checkout_of(configs, names[0]) if names else None
            if checkout is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "No such service with a checkout set"})
            return checkout

        def _commits(self, action: str):
            """Changes page actions: suggest groups, save the person's edit of them, stage a group, commit it or revert it; and
            fetch, pull, pull with rebase and push."""
            checkout = self._checkout()
            if checkout is None:
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > COMMITS_BODY_BYTES:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            if not isinstance(body, dict):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Send a JSON object"})
            try:
                if action == "suggest":
                    if reason := unavailable_reason(checkout.config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    return self._json(HTTPStatus.OK, commits.suggest(checkout))
                if action == "explain":  # Explain the Diff: one file's changes, explained by Claude
                    if reason := unavailable_reason(checkout.config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    return self._json(HTTPStatus.OK, commits.explain(checkout, body.get("path"), body.get("question"), body.get("earlier", [])))
                if action == "discuss":  # Discuss with agent: one group's changes, and what the person writes about them
                    if reason := unavailable_reason(checkout.config, scheduled=False):
                        return self._json(HTTPStatus.CONFLICT, {"error": reason})
                    return self._json(HTTPStatus.OK, commits.discuss(checkout, body.get("id"), body.get("message"), body.get("earlier", [])))
                if action == "groups":
                    return self._json(HTTPStatus.OK, {"groups": commits.save_groups(checkout.source, body.get("groups"))})
                if action in commits.SYNC_ACTIONS:
                    return self._json(HTTPStatus.OK, commits.sync(checkout, action))
                if action == "stage":
                    return self._json(HTTPStatus.OK, commits.stage(checkout, body.get("files")))
                if action == "revert":  # Revert: the group's changes out of the checkout, kept as a stash
                    return self._json(HTTPStatus.OK, commits.revert(checkout, configs, body.get("files"), body.get("subject", "")))
                return self._json(HTTPStatus.OK, commits.commit(checkout, body.get("id"), body.get("subject"), body.get("body", "")))
            except ValueError as e:
                return self._json(HTTPStatus.CONFLICT, {"error": str(e)})

        def _add_noticed(self):
            """Add observation: what the person noticed on an instance, and a file such as a log file. The analyst
            looks into it now, or after the analysis that is running."""
            config = self._instance()
            if config is None:
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > NOTICED_BODY_BYTES:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "The file is too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            if not isinstance(body, dict):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Send a JSON object"})
            text, name, attachment = body.get("text"), body.get("attachment_name"), body.get("attachment")
            if not isinstance(text, str) or not text.strip():
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Say what you noticed"})
            if not isinstance(name, (str, type(None))) or not isinstance(attachment, (str, type(None))):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Send the file as text"})
            if attachment and len(attachment) > ATTACHMENT_MAX_CHARS:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                                  {"error": f"The file is too large: send at most {ATTACHMENT_MAX_CHARS:,} characters, "
                                            "such as the end of the log"})

            def add(store: Store) -> int:
                noticed_id = store.add_noticed(text, (name or "").strip()[:200] or None, attachment)
                store.commit()
                return noticed_id

            noticed_id = self._with_store(config, add)
            if reason := unavailable_reason(config, scheduled=False):
                return self._json(HTTPStatus.OK, {"id": noticed_id, "not_started": reason})
            run_id = analysts[config.name].run("An observation from a person", background=True)
            self._json(HTTPStatus.OK, {"id": noticed_id, "run_id": run_id})

        def _address_issue(self):
            """Address this, on the Resilience page: the issue's suggested request, as the person edited it, becomes a
            feature request or an observation (looked into now), once per issue."""
            config = self._instance()
            if config is None:
                return
            kept = resilience.owner(configs, config)
            body = self._body(NOTICED_BODY_BYTES)
            if body is None:
                return
            kind = body.get("kind")
            try:
                made = resilience.address(kept, body.get("key"), kind, body.get("text"))
            except ValueError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            if kind == "noticed" and not made.get("already"):
                if reason := unavailable_reason(kept, scheduled=False):
                    made["not_started"] = reason
                else:
                    made["run_id"] = analysts[kept.name].run("An observation from a person", background=True)
            self._json(HTTPStatus.OK, made)

        def _item_action(self, kind: str, item_id: int, action: str):
            """Delete an observation, feature request or goal, or move it to another of the three (items.py). A
            moved observation is looked into now, as a new one is."""
            config = self._instance()
            if config is None:
                return
            body = self._body()
            if body is None:
                return
            to = body.get("to")
            try:
                if action == "delete":
                    return self._json(HTTPStatus.OK, items.delete(config, kind, item_id))
                moved = items.move(config, kind, item_id, to)
            except ValueError as e:
                return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            if to == "noticed":
                if reason := unavailable_reason(config, scheduled=False):
                    moved["not_started"] = reason
                else:
                    moved["run_id"] = analysts[config.name].run("An observation from a person", background=True)
            self._json(HTTPStatus.OK, moved)

        def _goal_action(self, path: str):
            """Add a goal, ask for the next step towards one now (a feature request), close one, or
            open it again."""
            config = self._instance()
            if config is None:
                return
            body = self._body(NOTICED_BODY_BYTES)
            if body is None:
                return
            try:
                if path == GOALS_PATH:
                    return self._json(HTTPStatus.OK, {"id": goals.add(config, body.get("text"))})
                match = GOAL_ACTION_PATH.match(path)
                goal_id, action = int(match.group(1)), match.group(2)
                if action == "step":
                    return self._json(HTTPStatus.OK, {"wanted_id": goals.suggest_step(config, goal_id)})
                return self._json(HTTPStatus.OK, goals.set_status(config, goal_id, "closed" if action == "close" else "open"))
            except ValueError as e:
                return self._json(HTTPStatus.CONFLICT, {"error": str(e)})

        def _body(self, limit: int = MAX_BODY_BYTES) -> dict | None:
            """The request's JSON object, or None (and the error sent)."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > limit:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Too large"})
                return None
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                return None
            if not isinstance(body, dict):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Send a JSON object"})
                return None
            return body

        def _add_wanted(self):
            """Feature request: what the person wants the service to do, and a file such as a spec. Fix this builds it."""
            config = self._instance()
            if config is None:
                return
            if reason := unavailable_reason(config, scheduled=False):
                return self._json(HTTPStatus.CONFLICT, {"error": reason})
            body = self._body(NOTICED_BODY_BYTES)
            if body is None:
                return
            text, name, attachment, tests = body.get("text"), body.get("attachment_name"), body.get("attachment"), body.get("tests", True)
            asked_by = body.get("asked_by")
            if asked_by is not None:
                if asked_by not in wanted.ASKERS:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": f"asked_by must be one of: {', '.join(wanted.ASKERS)}."})
                # Claude may ask only from this machine, whatever address the page listens on
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Claude may post feature requests only from this machine."})
            if not isinstance(text, str) or not text.strip():
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Say what the feature should do"})
            if not isinstance(name, (str, type(None))) or not isinstance(attachment, (str, type(None))):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Send the file as text"})
            if attachment and len(attachment) > ATTACHMENT_MAX_CHARS:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                                  {"error": f"The file is too large: send at most {ATTACHMENT_MAX_CHARS:,} characters"})
            if not isinstance(tests, bool):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "tests must be true or false."})
            wanted_id = wanted.add(config, text, (name or "").strip()[:200] or None, attachment, tests, asked_by=asked_by)
            self._json(HTTPStatus.OK, {"id": wanted_id})

        def _save_focus(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            service, text = (body.get("service"), body.get("focus")) if isinstance(body, dict) else (None, None)
            if not isinstance(service, str) or not isinstance(text, str):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Send the service and its focus as text."})
            try:
                saved = focus.save(configs, service, text)
            except ValueError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            self._json(HTTPStatus.OK, {"service": service, "focus": saved})

        def _turn_scanner(self):
            """Go ({"on": true}) or Stop ({"on": false}) for the source scanner."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Too large"})
            try:
                on = json.loads(self.rfile.read(length) or b"{}").get("on")
            except (json.JSONDecodeError, AttributeError):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            if not isinstance(on, bool):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "on must be true or false"})
            if on and (reason := scanner.unavailable()):
                return self._json(HTTPStatus.CONFLICT, {"error": reason})
            scanner.turn(on)
            self._json(HTTPStatus.OK, scanner.status())

        def _check_claude(self):
            """Ask Claude Code one tiny question. Every instance runs the same Claude Code, so the answer is kept for all."""
            if not claude_checking.acquire(blocking=False):
                return self._json(HTTPStatus.CONFLICT, {"error": "A check is already running"})
            try:
                result = check_claude(configs[0])
            finally:
                claude_checking.release()
            for c in configs:
                def keep(store: Store):
                    store.set_state("claude_check", result)
                    store.commit()
                self._with_store(c, keep)
            self._json(HTTPStatus.OK, result)

        def _run_analysis(self, config: Config):
            """Start an analysis now, whatever the schedule would decide (like `senti analyse --force`)."""
            reason = unavailable_reason(config, scheduled=False)
            if reason:
                return self._json(HTTPStatus.CONFLICT, {"error": reason})
            why = self._with_store(config, lambda s: decide(s, config)[1])
            run_id = analysts[config.name].run("By hand, from the page: " + why, background=True)
            if run_id is None:
                return self._json(HTTPStatus.CONFLICT, {"error": "An analysis is already running"})
            self._json(HTTPStatus.OK, {"run_id": run_id})

    return Handler


def make_server(configs: list[Config], host: str, port: int, extra_hosts: tuple[str, ...] = (),
                analysts: dict[str, Analyst] | None = None, scanner: Scanner | None = None) -> ThreadingHTTPServer:
    """`extra_hosts` are other names the page is reached by (e.g. behind a proxy)."""
    allowed_hosts: set[str] = set()
    server = ThreadingHTTPServer((host, port), make_handler(configs, allowed_hosts, analysts, scanner))

    def resume() -> None:
        for c in configs:
            try:
                fixer.resume(c)  # findings queued for Fix this before Senti stopped
            except Exception:
                logger.exception("Could not resume Fix this for %s", c.name)

    # In a thread, so that the page answers at once instead of waiting for every instance's queue
    threading.Thread(target=resume, name="fix-resume", daemon=True).start()
    port = server.server_address[1]
    names = {host, *extra_hosts} | ({"localhost", "127.0.0.1"} if host in ("127.0.0.1", "localhost") else set())
    allowed_hosts.update(f"{name}:{port}" for name in names)
    logger.info("Senti UI on http://%s:%s", host, port)
    return server


def commit_checkouts(configs: list[Config]) -> list[dict]:
    """The checkouts the Changes page can commit in: their services, how many files are changed in each, when each
    service was last worked on, and the checkout's git remotes."""
    out = []
    for checkout in commits.checkouts(configs):
        problem = commits.git_problem(checkout.source)
        listed, worked_on = [], {}
        try:
            if not problem:
                listed = commits.changes(checkout.source)
                folders = {}  # each service's folder in the checkout, from its first instance
                for c in configs:
                    if c.service in checkout.services:
                        folders.setdefault(c.service, c.folder)
                worked_on = commits.worked_on(checkout.source, folders, listed)
            changed = None if problem else len(listed)
        except ValueError as e:
            changed, problem = None, str(e)
        # worked_on: by service, when it was last worked on (uncommitted changes count as now), for the index page's order
        out.append({"source": checkout.source, "services": checkout.services, "changed": changed, "problem": problem,
                    "worked_on": worked_on, "remotes": [] if problem else commits.remotes(checkout.source)})
    return out


def help_text(configs: list[Config]) -> dict:
    """What a pack adds to the help page (packs/obp/help.py: OBP-API's Glossary item), or {"none": true}."""
    return obp_help.about(configs) or {"none": True}


def serve(configs: list[Config], host: str, port: int, extra_hosts: tuple[str, ...] = (),
          analysts: dict[str, Analyst] | None = None, scanner: Scanner | None = None) -> None:
    """Serve until interrupted."""
    server = make_server(configs, host, port, extra_hosts, analysts, scanner)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def serve_in_background(configs: list[Config], host: str, port: int, extra_hosts: tuple[str, ...] = (),
                        analysts: dict[str, Analyst] | None = None, scanner: Scanner | None = None) -> ThreadingHTTPServer:
    """Serve from a daemon thread, so it stops with the process. Call `shutdown()` on the result to stop sooner."""
    server = make_server(configs, host, port, extra_hosts, analysts, scanner)
    threading.Thread(target=server.serve_forever, name="sentinel-ui", daemon=True).start()
    return server
