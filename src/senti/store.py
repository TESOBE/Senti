"""Senti's memory: a SQLite database. All times are Unix epoch seconds (UTC)."""

import json
import re
import sqlite3
import time

from .masking import mask
from . import numbers
from .iso_controls import control_of

# What a row of findings is: a finding Senti made, or a feature request or observation a person (or Claude) added,
# which shares its number and place on the page (wanted, noticed). Everything that suggests, scores, learns or fixes
# reads only 'finding'.
KINDS = ("finding", "feature", "observation")
ITEM_KIND = {"wanted": "feature", "noticed": "observation"}
KIND_CATEGORY = {"feature": "feature request", "observation": "observation"}
GOAL_STEP = "goal step"  # what a feature request made towards a goal (wanted.goal_id) is called, as its category
TITLE_CHARS = 200


def observed_evidence(text: str) -> str:
    """An observation's evidence, as Fix this and Senti's answers read it: what the person noticed."""
    return f"A person noticed this on the instance, in their words: {text.strip()}"
SUMMARY_CHARS = 1000

SCHEMA = """
-- One row per poll of one source, so we know how long and how well we have been watching.
CREATE TABLE IF NOT EXISTS polls (
    id         INTEGER PRIMARY KEY,
    ts         INTEGER NOT NULL,
    source     TEXT NOT NULL,              -- 'log:error', 'log:warning', ..., 'telemetry'
    ok         INTEGER NOT NULL,           -- 0 when the poll failed
    fetched    INTEGER NOT NULL DEFAULT 0,
    new        INTEGER NOT NULL DEFAULT 0,
    gap        INTEGER NOT NULL DEFAULT 0, -- 1 when entries may have been missed since the last poll
    error      TEXT
);
CREATE INDEX IF NOT EXISTS polls_ts ON polls(ts);

-- One row per distinct problem.
CREATE TABLE IF NOT EXISTS signatures (
    id          TEXT PRIMARY KEY,
    level       TEXT NOT NULL,
    logger      TEXT NOT NULL,
    exception   TEXT NOT NULL,
    endpoint    TEXT NOT NULL,
    template    TEXT NOT NULL,
    first_seen  INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL,
    total_count INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'active'  -- active | dismissed (never suggest again)
);

-- How often each signature occurred, per time bucket.
CREATE TABLE IF NOT EXISTS observations (
    signature_id TEXT NOT NULL REFERENCES signatures(id),
    bucket_start INTEGER NOT NULL,
    count        INTEGER NOT NULL,
    PRIMARY KEY (signature_id, bucket_start)
);
CREATE INDEX IF NOT EXISTS observations_bucket ON observations(bucket_start);

-- The latest few examples per signature, for the analyst to read: the lines as logged, masked (masking.py) before they are stored.
CREATE TABLE IF NOT EXISTS samples (
    id           INTEGER PRIMARY KEY,
    signature_id TEXT NOT NULL REFERENCES signatures(id),
    ts           INTEGER NOT NULL,
    message      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS samples_signature ON samples(signature_id);

-- Which commit the instance ran, and when: from its root endpoint. A new row whenever it changes.
CREATE TABLE IF NOT EXISTS deployments (
    id         INTEGER PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    git_commit TEXT
);

CREATE TABLE IF NOT EXISTS telemetry_snapshots (
    id              INTEGER PRIMARY KEY,
    ts              INTEGER NOT NULL,
    api_instance_id TEXT,
    git_commit      TEXT
);
CREATE INDEX IF NOT EXISTS telemetry_snapshots_ts ON telemetry_snapshots(ts);

CREATE TABLE IF NOT EXISTS telemetry_values (
    snapshot_id INTEGER NOT NULL REFERENCES telemetry_snapshots(id) ON DELETE CASCADE,
    meter       TEXT NOT NULL,
    type        TEXT NOT NULL,
    tags        TEXT NOT NULL,             -- JSON object with sorted keys
    stat        TEXT NOT NULL,             -- count | total_time | max | value | ...
    value       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS telemetry_values_snapshot ON telemetry_values(snapshot_id);

-- OBP-API's own aggregate metrics (every API call it recorded), one row per time bucket.
-- Only counts and times: no user, consumer or consent ids are fetched.
CREATE TABLE IF NOT EXISTS metric_buckets (
    bucket_start      INTEGER PRIMARY KEY,
    count             INTEGER NOT NULL,
    avg_ms            REAL,
    min_ms            REAL,
    max_ms            REAL,
    distinct_users    INTEGER,
    distinct_consumers INTEGER,
    consent_calls     INTEGER,
    distinct_consents INTEGER
);

-- The analyst's conclusions. `key` is a stable slug the analyst reuses for the same problem.
CREATE TABLE IF NOT EXISTS findings (
    id            INTEGER PRIMARY KEY,
    key           TEXT NOT NULL UNIQUE,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT,                    -- two or three plain sentences: what is wrong and what it means
    category      TEXT NOT NULL,           -- bug | performance | security | reliability | readability | api-contract
    signature_ids TEXT NOT NULL,           -- JSON list
    evidence      TEXT NOT NULL,
    hypothesis    TEXT NOT NULL,
    files         TEXT NOT NULL,           -- JSON list of "path:line"
    suggested_fix TEXT NOT NULL,
    impact        INTEGER NOT NULL,        -- 1..5
    confidence    REAL NOT NULL,           -- 0..1
    effort        INTEGER NOT NULL,        -- 1..5
    trend         TEXT NOT NULL,           -- new | rising | stable | falling
    priority      REAL NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open',  -- open | suggested | accepted | acted | dismissed | later | fixed
    snoozed_until INTEGER,
    history       TEXT,                    -- JSON: per file, the commits that changed its lines (Trace history)
    introduced    TEXT,                    -- which commit introduced the problem, as judged by Trace history
    introduced_commit TEXT,                -- the same, split out: the commit's short hash
    introduced_when   TEXT,                --   its author date, YYYY-MM-DD
    introduced_who    TEXT,                --   its author
    introduced_where  TEXT,                --   the file it changed (answers before 2026-10-19 have none)
    trace_status  TEXT,                    -- running | done | failed
    recheck       TEXT,                    -- whether it is still an issue, as judged by Look again
    recheck_status TEXT,                   -- running | done | failed
    rechecked_at  INTEGER,
    fix_status    TEXT,                    -- queued | running | ready (prepared in the background) | staging (ready, moving to the working tree) | staged | committed
                                           -- | skipped | failed | discarded (Fix this)
    fix           TEXT,                    -- Fix this: the commit, or why not, and Claude's one line
    fix_at        INTEGER,
    fix_message   TEXT,                    -- the commit message Claude suggests, for a person to edit
    fix_files     TEXT,                    -- JSON list of the files the staged fix changes, and its by-hand script's
    -- fix_by_hand (added later): a script for the person to run, for the files Senti may not change (fixer.BY_HAND)
    fix_patch     TEXT,                    -- the staged fix, to take it back out (Discard)
    bug_class     TEXT,                    -- the kind of bug, for counting what was fixed (classes.py)
    iso_control   TEXT,                    -- the ISO 27001 Annex A control it relates to ("A.8.3"), "-" for none;
                                           -- NULL: not judged yet (iso27001.py)
    fix_tests     INTEGER,                 -- 0: Fix this without tests (the tests are left to CI); else they are run
    reply         TEXT,                    -- the agent's answer to the person's latest comment (replies.py)
    reply_to      TEXT,                    -- that comment
    reply_status  TEXT,                    -- running | done | failed
    replied_at    INTEGER,
    easy_to_attempt TEXT,                  -- how easy an attack using the problem is to attempt: very_easy | easy |
                                           -- harder | hard (reach.py, EASES). NULL: not judged yet
    obscurity_only INTEGER,                -- 1: only an id or address the attacker is never shown stands in the way
                                           -- (reach.py). NULL: not judged yet
    in_focus      INTEGER                  -- 1: within the person's focus for the service (focus.py); raises the
                                           -- priority (FOCUS_WEIGHT). NULL: not judged against the current focus
);

-- Fix this: everything Claude did for a finding's latest fix, tool results too (kind: thinking | note | tool |
-- result | sentinel)
CREATE TABLE IF NOT EXISTS fix_steps (
    id         INTEGER PRIMARY KEY,
    finding_id INTEGER NOT NULL REFERENCES findings(id),
    ts         INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fix_steps_finding ON fix_steps(finding_id);

-- What was shown to people, and when.
CREATE TABLE IF NOT EXISTS suggestions (
    id         INTEGER PRIMARY KEY,
    finding_id INTEGER NOT NULL REFERENCES findings(id),
    ts         INTEGER NOT NULL,
    digest     TEXT NOT NULL
);

-- What people said about it.
CREATE TABLE IF NOT EXISTS feedback (
    id         INTEGER PRIMARY KEY,
    finding_id INTEGER NOT NULL REFERENCES findings(id),
    ts         INTEGER NOT NULL,
    verdict    TEXT NOT NULL,              -- relevant | important | urgent | acted | dismissed | later | fixed | comment
                                           -- (accepted: before relevant, important and urgent)
    comment    TEXT,
    previous_status        TEXT,           -- the finding's status before, for Undo
    previous_snoozed_until INTEGER,
    from_sentinel INTEGER NOT NULL DEFAULT 0,  -- 1 when Senti recorded it (Look again), not a person
    reply      TEXT                        -- Senti's answer to this comment (replies.py), kept so every answer stays with its comment
);

-- Each time the analyst ran (headless Claude Code), and the steps it took: tool calls and notes, never tool results.
CREATE TABLE IF NOT EXISTS analysis_runs (
    id         INTEGER PRIMARY KEY,
    started_at INTEGER NOT NULL,
    ended_at   INTEGER,
    trigger    TEXT NOT NULL,              -- why it ran
    status     TEXT NOT NULL,              -- running | done | failed
    pid        INTEGER,                    -- the Senti process running it, to tell a stale 'running' row
    cost_usd   REAL,
    result     TEXT,                       -- the analyst's closing reply
    error      TEXT
);

CREATE TABLE IF NOT EXISTS analysis_steps (
    id     INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
    ts     INTEGER NOT NULL,
    kind   TEXT NOT NULL,                  -- thinking | tool | note
    text   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS analysis_steps_run ON analysis_steps(run_id);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- What a person noticed on this instance and told Senti (Add observation), and what the analyst made of it.
CREATE TABLE IF NOT EXISTS noticed (
    id              INTEGER PRIMARY KEY,
    ts              INTEGER NOT NULL,
    text            TEXT NOT NULL,         -- what the person noticed, in their words
    attachment_name TEXT,                  -- the file they added, such as a log file
    attachment      TEXT,
    answered_at     INTEGER,               -- when the analyst looked into it
    finding_id      INTEGER REFERENCES findings(id),  -- the finding it raised or updated, if any
    answer          TEXT                   -- what the analyst found, in a sentence or two
);

-- What a person wants a service to do that it does not do yet (Feature request). Fix this builds it, as it fixes a
-- finding: one change, staged for the person to review and commit. The fix_ columns are as a finding's.
CREATE TABLE IF NOT EXISTS wanted (
    id              INTEGER PRIMARY KEY,
    ts              INTEGER NOT NULL,
    text            TEXT NOT NULL,         -- what the person wants, in their words
    attachment_name TEXT,                  -- a file they added, such as a spec
    attachment      TEXT,
    tests           INTEGER NOT NULL DEFAULT 1,  -- built with its tests (0: without; CI runs them)
    fix_status      TEXT,                  -- NULL (not built) | queued | running | staged | committed | discarded
                                           -- | failed | skipped (found done already)
    fix             TEXT,                  -- what Claude reported, or the commit
    fix_at          INTEGER,
    fix_message     TEXT,
    fix_files       TEXT,
    fix_patch       TEXT,
    fix_by_hand     TEXT,
    fix_front       INTEGER                -- when it was moved to the front of the queue
);

-- Goals (goals.py): a medium to long term aim for the service. Senti tells every AI run about the open ones, and
-- suggests a feature request towards one at most once a day. One from a Resilience issue is met when the issue is gone.
CREATE TABLE IF NOT EXISTS goals (
    id        INTEGER PRIMARY KEY,
    ts        INTEGER NOT NULL,
    text      TEXT NOT NULL,               -- the aim, in the person's words
    measure   TEXT,                        -- JSON {"part", "item"}: the Resilience item that shows whether it is met
    progress  TEXT,                        -- that item's latest value, such as "72 %"
    status    TEXT NOT NULL DEFAULT 'open',  -- open | met (by its measure) | closed (by the person)
    done_at   INTEGER,
    step_at   INTEGER                      -- when Senti last suggested a step towards it
);

-- Everything Claude and Senti did while building a feature request (its latest build), as fix_steps is for a finding.
CREATE TABLE IF NOT EXISTS wanted_steps (
    id        INTEGER PRIMARY KEY,
    wanted_id INTEGER NOT NULL REFERENCES wanted(id) ON DELETE CASCADE,
    ts        INTEGER NOT NULL,
    kind      TEXT NOT NULL,
    text      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS wanted_steps_wanted ON wanted_steps(wanted_id);

-- The Resilience score (resilience.py): its latest measure at each commit of the service's checkout.
CREATE TABLE IF NOT EXISTS resilience (
    git_commit   TEXT PRIMARY KEY,
    ts           INTEGER NOT NULL,         -- when it was measured
    committed_at INTEGER,                  -- the commit's own date
    score        INTEGER,                  -- 0..100; NULL when none of its inputs could be measured
    parts        TEXT NOT NULL             -- JSON: each input's score and what it is made of, or why it is missing
);

-- Careless-edit probes (resilience.py): a plausible mistake Claude made in Senti's worktree, which Senti then threw
-- away, and whether a test or check caught it.
CREATE TABLE IF NOT EXISTS probes (
    id         INTEGER PRIMARY KEY,
    queued_at  INTEGER NOT NULL,
    done_at    INTEGER,
    git_commit TEXT,                       -- the commit it was made on
    status     TEXT NOT NULL,              -- queued | running | caught | missed | invalid (did not compile) | failed
    convention TEXT,                       -- the rule the mistake breaks
    mistake    TEXT,
    files      TEXT,                       -- JSON list
    caught_by  TEXT,                       -- what caught it, or what ran and passed
    answer     TEXT,                       -- Claude's answer, or why the probe failed
    cost_usd   REAL,
    wanted_id  INTEGER,                    -- the feature request for a guard it led to, if any
    iso_control TEXT                       -- the ISO 27001 control the broken rule protects ("A.8.3"), "-" for none;
                                           -- NULL: not judged yet (iso27001.py)
);

-- Every measure of the Resilience score, for its history over days (one row per measure, where `resilience` keeps
-- the latest at each commit).
CREATE TABLE IF NOT EXISTS resilience_history (
    ts         INTEGER NOT NULL,
    git_commit TEXT NOT NULL,
    score      INTEGER,
    parts      TEXT NOT NULL               -- JSON: each input's score, or null where it could not be measured
);
CREATE INDEX IF NOT EXISTS resilience_history_ts ON resilience_history (ts);

-- Test coverage measured by Senti (covered.py): the service's tests run with coverage in Senti's worktree.
CREATE TABLE IF NOT EXISTS coverage_runs (
    id         INTEGER PRIMARY KEY,
    queued_at  INTEGER NOT NULL,
    started_at INTEGER,
    done_at    INTEGER,
    git_commit TEXT,
    status     TEXT NOT NULL,              -- queued | running | done | failed
    covered    INTEGER,                    -- lines (statements for Go) the tests ran, not counting the tests' own
    total      INTEGER,
    reports    TEXT,                       -- JSON list of the reports read
    said       TEXT                        -- why it failed
);
"""

RUNNING_SECONDS = 10 * 60  # an instance that told its commit within this time is running (it is asked at every poll)
SAMPLES_PER_SIGNATURE = 5  # the latest lines kept for each signature
SAMPLE_SPACING_SECONDS = 600  # how long after the newest kept line a new one replaces the oldest
TREND_WEIGHTS = {"new": 1.5, "rising": 1.3, "stable": 1.0, "falling": 0.6}
VERDICTS = ("relevant", "important", "urgent", "acted", "dismissed", "later", "fixed")
GRADES = ("relevant", "important", "urgent")  # how much a finding matters to the person; its status stays as it is
UNDO_SECONDS = 600  # how long feedback given on the page can be taken back
COMMENT = "comment"  # feedback that is only a comment from a person: the finding's status stays as it is
CATEGORIES = {"bug", "performance", "security", "reliability", "readability", "api-contract"}


COMMIT = re.compile(r"[0-9a-f]{7,40}")
INTRODUCED = re.compile(r"^Introduced in (?P<commit>[0-9a-f]{7,40}) \((?P<when>\d{4}-\d{2}-\d{2}), (?P<who>[^)]+)\)"
                        r"(?: in (?P<where>\S+?))?: ")


def introduced_parts(answer: str | None) -> tuple[str | None, str | None, str | None, str | None]:
    """Trace history's "Introduced in <commit> (<when>, <who>) in <where>: ..." as (commit, when, who, where);
    all None for any other answer ("Predates ...", "Could not tell ...")."""
    m = INTRODUCED.match(answer or "")
    return (m["commit"], m["when"], m["who"].strip(), m["where"]) if m else (None, None, None, None)


def now() -> int:
    return int(time.time())


# How easy an attack using a problem is to attempt, judged by reach.py: what the attacker needs at least. The easier,
# the sooner the problem comes. Each level has its weight (a slider on the Settings page); not judged yet counts as 1.
EASES = {
    "very_easy": ("Very easy to attempt: no login", 2.0),
    "easy": ("Easy to attempt: any login", 1.5),
    "harder": ("Harder to attempt: needs a Role", 0.7),
    "hard": ("Hard to attempt: needs administrator rights or access inside the network", 0.3),
}
# A problem that only an id or address the attacker is never shown protects. That is weak protection, so it lowers
# the priority only a little.
OBSCURITY_ONLY_WEIGHT = 0.8
FOCUS_WEIGHT = 1.5  # a problem within what the person asked Senti to focus on comes sooner

# How much each part of a finding counts towards its priority, as the Settings page can change them (scoring.py).
# Impact, confidence and effort are powers: 1 counts the part as it is, 0 ignores it, 2 counts it twice over.
# The rest multiply the priority. These defaults give the priority Senti has always worked out.
SCORING = "scoring"  # state key: {"weights": {...}, "saved_at": ...}
DEFAULT_WEIGHTS = {"impact": 1.0, "confidence": 1.0, "effort": 1.0,
                   **{f"trend_{trend}": weight for trend, weight in TREND_WEIGHTS.items()},
                   **{f"ease_{ease}": weight for ease, (_, weight) in EASES.items()},
                   "obscurity_only": OBSCURITY_ONLY_WEIGHT, "in_focus": FOCUS_WEIGHT}


# What each trend says about a finding from log messages, for the priority's popup on the page
TREND_SAYS = {"new": "Senti has only just started to see it in the logs.",
              "rising": "Senti sees it in the logs more often than before.",
              "stable": "Senti sees it in the logs about as often as before.",
              "falling": "Senti sees it in the logs less often than before."}
TREND_NAMES = {"new": "New problems", "rising": "Rising problems", "stable": "Steady problems",
               "falling": "Falling problems"}


def priority_parts(impact: int, confidence: float, effort: int, trend: str, from_logs: bool = True,
                   easy_to_attempt: str | None = None, obscurity_only: bool = False, in_focus: bool = False,
                   weights: dict | None = None) -> dict:
    """What a finding's priority is made of: each part that applies to it, with its value in words, its weight on
    the Settings page and the factor it multiplies the priority by (effort divides it), and the priority itself.
    priority_of takes its number from here, so the page's explanation and the priority cannot differ.

    For the page's chart, each part also has `best`: what it would multiply the priority by at its best value
    (impact 5, confidence 100%, effort 1, the highest trend or ease weight, not protected only by obscurity). And
    `highest` is the highest priority a finding like this one can have with these weights: every part that applies
    at its best, easy to attempt at its best even when not judged yet, and the focus weight only when in focus."""
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    best_trend = max(w[f"trend_{t}"] for t in TREND_WEIGHTS)
    best_ease = max(w[f"ease_{e}"] for e in EASES)

    def part(key, name, says, weight_key, factor, best, divides=False):
        return {"key": key, "name": name, "says": says, "weight_key": weight_key, "weight": w[weight_key],
                "factor": factor, "divides": divides, "best": best}

    parts = [part("impact", "Impact", f"Its impact is {impact} out of 5.", "impact", impact ** w["impact"],
                  5 ** w["impact"]),
             part("confidence", "Confidence", f"Senti is {round(confidence * 100)}% sure it is real.", "confidence",
                  confidence ** w["confidence"], 1),
             part("effort", "Effort", f"The work to fix it is {effort} out of 5.", "effort", effort ** w["effort"],
                  1, divides=True)]
    if from_logs:  # a finding found by reading code or by a scanner has no trend, however it was labelled
        parts.append(part("trend", TREND_NAMES[trend], TREND_SAYS[trend], f"trend_{trend}", w[f"trend_{trend}"],
                          best_trend))
    if easy_to_attempt:  # not judged yet counts as 1, so it is left out
        parts.append(part("easy_to_attempt", EASES[easy_to_attempt][0].split(":")[0],
                          f"{EASES[easy_to_attempt][0]}.", f"ease_{easy_to_attempt}", w[f"ease_{easy_to_attempt}"],
                          best_ease))
    if obscurity_only:
        parts.append(part("obscurity_only", "Protected only by obscurity",
                          "Only an id or address the attacker is never shown protects it.", "obscurity_only",
                          w["obscurity_only"], 1))
    if in_focus:
        parts.append(part("in_focus", "In focus", "It is within what you asked Senti to focus on for its service.",
                          "in_focus", w["in_focus"], w["in_focus"]))
    # Multiplied in the order Senti has always used, so the rounded priority stays exactly as it was
    factor = {p["key"]: p["factor"] for p in parts}
    priority = (factor["impact"] * factor["confidence"] * factor.get("trend", 1) / factor["effort"]
                * factor.get("easy_to_attempt", 1) * factor.get("obscurity_only", 1) * factor.get("in_focus", 1))
    highest = (5 ** w["impact"] * (best_trend if from_logs else 1) * best_ease * (w["in_focus"] if in_focus else 1))
    return {"parts": parts, "priority": round(priority, 3), "highest": round(highest, 3)}


def priority_of(impact: int, confidence: float, effort: int, trend: str, from_logs: bool = True,
                easy_to_attempt: str | None = None, obscurity_only: bool = False, in_focus: bool = False,
                weights: dict | None = None) -> float:
    """A finding's priority. Its trend counts only when the finding comes from log messages (`from_logs`): one found
    by reading code or by a scanner has no trend, however it was labelled."""
    return priority_parts(impact, confidence, effort, trend, from_logs, easy_to_attempt, obscurity_only, in_focus,
                          weights)["priority"]


def priority_parts_of_row(f, weights: dict | None = None) -> dict:
    """What the priority of a finding as the database holds it is made of (priority_parts)."""
    return priority_parts(f["impact"], f["confidence"], f["effort"], f["trend"],
                          bool(json.loads(f["signature_ids"] or "[]")), f["easy_to_attempt"], bool(f["obscurity_only"]),
                          bool(f["in_focus"]), weights)


def priority_of_row(f, weights: dict | None = None) -> float:
    """The priority of a finding as the database holds it."""
    return priority_parts_of_row(f, weights)["priority"]


# Where a finding came from, for the page's From filter and Fix all from: read from its key's prefix (sonar.py,
# build.py, images.py) or its origin (held.CODE), else the analyst, who reads the instance's logs and metrics
SOURCES = ("sonarcloud", "build", "image", "code", "analyst", "feature", "observation")


def source_of(key: str, origin: str | None) -> str:
    for prefix, source in (("sonar:", "sonarcloud"), ("build:", "build"), ("image:", "image"),
                           ("feature:", "feature"), ("observation:", "observation")):
        if key.startswith(prefix):
            return source
    return "code" if origin == "code" else "analyst"


# How long opening or writing to the database waits for another connection's write to finish before it fails
DATABASE_WAIT_SECONDS = 30


class Store:
    def __init__(self, path: str):
        # Many threads and instances open the database at once (most at start-up): wait up to DATABASE_WAIT_SECONDS
        # for another's write to finish, rather than failing with "database is locked" after Python's 5 seconds
        self.db = sqlite3.connect(path, timeout=DATABASE_WAIT_SECONDS)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA secure_delete=ON")  # what is deleted (old log lines) is overwritten in the file, not just let go
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'wanted_parts'").fetchone():
            self._unplan_feature_requests(path)  # before SCHEMA, whose wanted_steps is the new one
        self.db.executescript(SCHEMA)
        if "previous_status" not in {r[1] for r in self.db.execute("PRAGMA table_info(feedback)")}:
            self.db.execute("ALTER TABLE feedback ADD COLUMN previous_status TEXT")
            self.db.execute("ALTER TABLE feedback ADD COLUMN previous_snoozed_until INTEGER")
        if "from_sentinel" not in {r[1] for r in self.db.execute("PRAGMA table_info(feedback)")}:
            self.db.execute("ALTER TABLE feedback ADD COLUMN from_sentinel INTEGER NOT NULL DEFAULT 0")
            self.db.execute("UPDATE feedback SET from_sentinel = 1 WHERE comment LIKE 'Look again: %'")
        if "reply" not in {r[1] for r in self.db.execute("PRAGMA table_info(feedback)")}:
            self.db.execute("ALTER TABLE feedback ADD COLUMN reply TEXT")  # answers given before this were kept only for the latest comment
        # A rating once marked a finding accepted (Done): put back the status it had before, where the rating is the
        # latest response that changed it
        latest = ("(SELECT fb.{} FROM feedback fb WHERE fb.finding_id = findings.id AND fb.verdict != 'comment' "
                  "ORDER BY fb.id DESC LIMIT 1)")
        rated = f"status = 'accepted' AND {latest.format('verdict')} IN ('relevant', 'important', 'urgent')"
        if self.db.execute(f"SELECT 1 FROM findings WHERE {rated} LIMIT 1").fetchone():
            self.db.execute(f"UPDATE findings SET status = {latest.format('previous_status')} WHERE {rated}")
            self.db.commit()
        have = {r[1] for r in self.db.execute("PRAGMA table_info(findings)")}
        # "Needs a guessed id", then "Hard to reach", became Easy to attempt and Protected only by obscurity: two
        # questions in place of one, so every finding is judged again (reach.py), and its priority worked out again
        retired = [column for column in ("needs_id", "hard_to_reach") if column in have]
        for column in retired:
            self.db.execute(f"ALTER TABLE findings DROP COLUMN {column}")
        have -= set(retired)
        added = {"summary": "TEXT", "history": "TEXT", "introduced": "TEXT", "trace_status": "TEXT", "recheck": "TEXT",
                 "recheck_status": "TEXT", "rechecked_at": "INTEGER", "fix_status": "TEXT", "fix": "TEXT",
                 "fix_at": "INTEGER", "fix_message": "TEXT", "fix_files": "TEXT", "fix_patch": "TEXT",
                 "introduced_commit": "TEXT", "introduced_when": "TEXT", "introduced_who": "TEXT",
                 "introduced_where": "TEXT", "bug_class": "TEXT", "iso_control": "TEXT",
                 "easy_to_attempt": "TEXT", "obscurity_only": "INTEGER", "fix_tests": "INTEGER", "in_focus": "INTEGER",
                 "reply": "TEXT", "reply_to": "TEXT", "reply_status": "TEXT", "replied_at": "INTEGER",
                 "origin": "TEXT",
                 "fix_base": "TEXT", "fix_by_hand": "TEXT",
                 "fix_front": "INTEGER"}  # after the first databases were made; fix_base: the commit a fix was made against
        for column, kind in added.items():
            if column not in have:
                self.db.execute(f"ALTER TABLE findings ADD COLUMN {column} {kind}")
        if "fix_front" not in have:  # before it, fix_at 0 meant the front of the queue
            self.db.execute("UPDATE findings SET fix_front = 1, fix_at = 1 WHERE fix_status = 'queued' AND fix_at = 0")
            self.db.commit()
        if "introduced_commit" not in have:  # split the answers Trace history gave before these columns
            for r in self.db.execute("SELECT id, introduced FROM findings WHERE introduced IS NOT NULL").fetchall():
                self.db.execute("UPDATE findings SET introduced_commit = ?, introduced_when = ?, introduced_who = ?, "
                                "introduced_where = ? WHERE id = ?", (*introduced_parts(r["introduced"]), r["id"]))
            self.db.commit()
        if retired or "easy_to_attempt" not in have:  # priorities worked out with the old columns or trend rule
            self.rework_priorities()
            self.db.commit()

        if "iso_control" not in {r[1] for r in self.db.execute("PRAGMA table_info(probes)")}:
            self.db.execute("ALTER TABLE probes ADD COLUMN iso_control TEXT")  # iso27001.py
        if "goal_id" not in {r[1] for r in self.db.execute("PRAGMA table_info(wanted)")}:
            self.db.execute("ALTER TABLE wanted ADD COLUMN goal_id INTEGER")  # the goal it is a step towards, if any
        if "asked_by" not in {r[1] for r in self.db.execute("PRAGMA table_info(wanted)")}:
            # Who asked: NULL for the person, 'claude' for a request Claude posted to the API from this machine
            self.db.execute("ALTER TABLE wanted ADD COLUMN asked_by TEXT")
        if "kind" not in {r[1] for r in self.db.execute("PRAGMA table_info(findings)")}:
            self.db.execute("ALTER TABLE findings ADD COLUMN kind TEXT NOT NULL DEFAULT 'finding'")  # KINDS
            self.db.commit()
            self._make_items_findings(path)
        # An observation's row carries what was noticed as its evidence (rows made before did not)
        for r in self.db.execute("SELECT f.id, n.text FROM findings f JOIN noticed n ON n.id = f.id "
                                 "WHERE f.kind = 'observation' AND f.evidence = ''").fetchall():
            self.db.execute("UPDATE findings SET evidence = ? WHERE id = ?", (observed_evidence(r["text"]), r["id"]))
        # A feature request towards a goal is a goal step: named so wherever it is shown. Checked by reading first, so
        # that opening the database writes nothing when nothing needs changing (a write waits for every other writer)
        to_step = "kind = 'feature' AND category != ? AND id IN (SELECT id FROM wanted WHERE goal_id IS NOT NULL)"
        from_step = "kind = 'feature' AND category = ? AND id IN (SELECT id FROM wanted WHERE goal_id IS NULL)"
        if self.db.execute(f"SELECT 1 FROM findings WHERE {to_step} LIMIT 1", (GOAL_STEP,)).fetchone():
            self.db.execute(f"UPDATE findings SET category = ? WHERE {to_step}", (GOAL_STEP, GOAL_STEP))
        if self.db.execute(f"SELECT 1 FROM findings WHERE {from_step} LIMIT 1", (GOAL_STEP,)).fetchone():
            self.db.execute(f"UPDATE findings SET category = ? WHERE {from_step}", (KIND_CATEGORY["feature"], GOAL_STEP))
        self.db.commit()
        self._reword_old_guards()
        self._mask_old_samples()

    def _mask_old_samples(self) -> None:
        """Mask the samples stored unmasked: those kept before masking.py, and those a Senti still running older code
        keeps until it is restarted. Each time the database is opened, the rows added since the last time are masked
        (masking twice changes nothing). secure_delete overwrites the old text in the file, and the checkpoint clears it
        from the write-ahead log."""
        upto = self.get_state("samples_masked_upto", 0)
        rows = self.db.execute("SELECT id, message FROM samples WHERE id > ? ORDER BY id", (upto,)).fetchall()
        if not rows:
            return
        changed = 0
        for r in rows:
            masked = mask(r["message"])
            if masked != r["message"]:
                self.db.execute("UPDATE samples SET message = ? WHERE id = ?", (masked, r["id"]))
                changed += 1
        self.set_state("samples_masked_upto", rows[-1]["id"])
        self.db.commit()
        # The checkpoint needs every other connection to pause, so it runs only when unmasked text was overwritten
        # (rows stored by the current code are masked already, and most opens find nothing to change)
        if changed:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _unplan_feature_requests(self, path: str) -> None:
        """Once: feature requests were planned in parts, each built and committed on its own. Now Fix this builds a
        request in one go, so the parts go. A request takes the fix of the part that is queued, being built or staged,
        else of the one tried last; one with parts not built yet is not built, and what was committed for it goes in
        its fix, for the next build to know. What the person added (notes, and their notes for parts) becomes their
        comments on it, which every build follows. The logs of the parts' builds are not kept. A copy of the
        database from before is kept next to it."""
        if path != ":memory:":
            backup = sqlite3.connect(f"{path}.before-one-change.bak")
            self.db.backup(backup)
            backup.close()
        have = {r[1] for r in self.db.execute("PRAGMA table_info(wanted)")}
        for column, kind in {"fix_status": "TEXT", "fix": "TEXT", "fix_at": "INTEGER", "fix_message": "TEXT",
                             "fix_files": "TEXT", "fix_patch": "TEXT", "fix_by_hand": "TEXT",
                             "fix_front": "INTEGER"}.items():
            if column not in have:
                self.db.execute(f"ALTER TABLE wanted ADD COLUMN {column} {kind}")
        part_columns = {r[1] for r in self.db.execute("PRAGMA table_info(wanted_parts)")}
        has_findings = self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'findings'").fetchone()
        # Databases this old have feature requests with no row among the findings, so nothing to comment on
        full_feedback = {"previous_status", "from_sentinel"} <= {r[1] for r in self.db.execute("PRAGMA table_info(feedback)")}
        for request in self.db.execute("SELECT * FROM wanted").fetchall():
            parts = [dict(r) for r in self.db.execute("SELECT * FROM wanted_parts WHERE wanted_id = ? ORDER BY position",
                                                      (request["id"],))]
            live = next((p for status in ("staged", "running", "queued") for p in parts if p["fix_status"] == status), None)
            tried = [p for p in parts if p["fix_status"]]
            done = [p for p in parts if p["fix_status"] in ("committed", "skipped")]
            if live:
                took = live
            elif parts and len(done) == len(parts):
                took = max(done, key=lambda p: p["fix_at"] or 0)
            else:  # not built, or built only in part: the commits made so far tell the next build where it stands
                took = None
            fix = (took["fix"] if took else "; ".join(f"Committed before: {p['fix']}" for p in done if p["fix_status"] == "committed")
                   or (max(tried, key=lambda p: p["fix_at"] or 0)["fix"] if tried else None))
            self.db.execute("UPDATE wanted SET fix_status = ?, fix = ?, fix_at = ?, fix_message = ?, fix_files = ?, "
                            "fix_patch = ?, fix_by_hand = ?, fix_front = ? WHERE id = ?",
                            ("queued" if took and took["fix_status"] == "running" else took["fix_status"] if took else None,
                             fix, took["fix_at"] if took else None, took["fix_message"] if took else None,
                             took["fix_files"] if took else None, took["fix_patch"] if took else None,
                             took.get("fix_by_hand") if took and "fix_by_hand" in part_columns else None,
                             took.get("fix_front") if took and "fix_front" in part_columns else None, request["id"]))
            added = json.loads(request["notes"] or "[]") if "notes" in request.keys() else []
            added += [p["comment"] for p in parts if p.get("comment")]
            row = self.db.execute("SELECT status, snoozed_until FROM findings WHERE id = ? AND kind = 'feature'",
                                  (request["id"],)).fetchone() if has_findings and self._has_kind() and full_feedback else None
            for i, note in enumerate(added):  # as comments on its row, which Fix this follows
                if row:
                    self.db.execute("INSERT INTO feedback (finding_id, ts, verdict, comment, previous_status, "
                                    "previous_snoozed_until, from_sentinel) VALUES (?, ?, 'comment', ?, ?, ?, 0)",
                                    (request["id"], (request["ts"] or 0) + i + 1, note, row["status"], row["snoozed_until"]))
        self.db.execute("DROP TABLE IF EXISTS wanted_steps")
        self.db.execute("DROP TABLE wanted_parts")
        for column in ("notes", "plan_status", "plan_pid", "plan", "questions", "plan_error", "planned_at"):
            if column in have:
                self.db.execute(f"ALTER TABLE wanted DROP COLUMN {column}")
        self.db.commit()

    def _has_kind(self) -> bool:
        return "kind" in {r[1] for r in self.db.execute("PRAGMA table_info(findings)")}

    def _make_items_findings(self, path: str) -> None:
        """Once: give each feature request and observation made before kinds a findings row (its number, kind and
        place on the page), after a new number from the shared counter, because its old one may be a finding's too.
        What points at the old number (build logs, probes, what Senti noted it made) points at the new one. A copy of the
        database from before is kept next to it."""
        old = {"wanted": [r[0] for r in self.db.execute("SELECT id FROM wanted ORDER BY id")],
               "noticed": [r[0] for r in self.db.execute("SELECT id FROM noticed ORDER BY id")]}
        if not old["wanted"] and not old["noticed"]:
            return
        if path != ":memory:":
            backup = sqlite3.connect(f"{path}.before-kinds.bak")
            self.db.backup(backup)
            backup.close()
        self.db.execute("PRAGMA foreign_keys=OFF")  # its build log moves with the request, one statement at a time
        moved: dict[tuple[str, int], int] = {}
        for table, ids in old.items():
            for item_id in ids:
                number = numbers.take(self._highest())
                self.db.execute(f"UPDATE {table} SET id = ? WHERE id = ?", (number, item_id))
                if table == "wanted":
                    self.db.execute("UPDATE wanted_steps SET wanted_id = ? WHERE wanted_id = ?", (number, item_id))
                    self.db.execute("UPDATE probes SET wanted_id = ? WHERE wanted_id = ?", (number, item_id))
                row = self.db.execute(f"SELECT text, ts FROM {table} WHERE id = ?", (number,)).fetchone()
                self.add_item_finding(ITEM_KIND[table], number, row["text"], row["ts"])
                moved[(table, item_id)] = number
        for r in self.db.execute("SELECT key, value FROM state").fetchall():  # what Senti noted it made
            value = json.loads(r["value"])
            if r["key"].startswith("resilience-suggested:") and isinstance(value, int) and ("wanted", value) in moved:
                self.set_state(r["key"], moved[("wanted", value)])
            elif isinstance(value, dict) and (value.get("kind"), value.get("id")) in moved:
                self.set_state(r["key"], {**value, "id": moved[(value["kind"], value["id"])]})
        self.db.commit()
        self.db.execute("PRAGMA foreign_keys=ON")

    def _highest(self) -> int:
        """The highest number in this database: a new one from the shared counter goes above it (numbers.py)."""
        return max(self.db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
                   for table in ("findings", "wanted", "noticed"))

    def add_item_finding(self, kind: str, number: int, text: str, ts: int | None = None, category: str | None = None) -> None:
        """A feature request's or observation's row among the findings, with its number: where the page shows it
        (To review first). It is never suggested, scored, learnt from or fixed with Fix this: those read only kind
        'finding'."""
        ts = ts or now()
        first = (text.strip().splitlines() or [""])[0][:TITLE_CHARS]
        self.db.execute(
            """INSERT INTO findings (id, key, created_at, updated_at, title, summary, category, signature_ids, evidence,
               hypothesis, files, suggested_fix, impact, confidence, effort, trend, priority, status, kind)
               VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, '', '[]', '', 0, 0, 0, 'new', 0, 'suggested', ?)""",
            (number, f"{kind}:{number}", ts, ts, first, text.strip()[:SUMMARY_CHARS], category or KIND_CATEGORY[kind],
             observed_evidence(text) if kind == "observation" else "", kind))

    def retext_item_finding(self, kind: str, number: int, text: str) -> None:
        """The person changed the item's text: its row among the findings shows the new one."""
        self.db.execute("UPDATE findings SET title = ?, summary = ?, updated_at = ? WHERE id = ? AND kind = ?",
                        ((text.strip().splitlines() or [""])[0][:TITLE_CHARS], text.strip()[:SUMMARY_CHARS], now(),
                         number, kind))

    def drop_item_finding(self, kind: str, number: int) -> None:
        """Take a feature request's or observation's row out of the findings, with what hangs on it."""
        self.db.execute("DELETE FROM feedback WHERE finding_id = ?", (number,))
        self.db.execute("DELETE FROM findings WHERE id = ? AND kind = ?", (number, kind))

    def _reword_old_guards(self) -> None:
        """Rewrite goals and feature requests that hold a guard request in its old, dense wording (resilience.py)."""
        from .resilience import reword_old_guards  # here, because resilience.py uses the store
        old = "Add a guard that catches this careless mistake%"
        for table in ("goals", "wanted"):
            rows = self.db.execute(f"SELECT id, text FROM {table} WHERE text LIKE ?", ("%" + old,)).fetchall()
            for row in rows:
                if (text := reword_old_guards(row[1])) != row[1]:
                    self.db.execute(f"UPDATE {table} SET text = ? WHERE id = ?", (text, row[0]))
        if self.db.in_transaction:
            self.db.commit()

    def open_goals(self) -> list[str]:
        """The open goals' texts, oldest first: what every AI run on the service is told (context.py)."""
        return [r[0] for r in self.db.execute("SELECT text FROM goals WHERE status = 'open' ORDER BY id")]

    def close(self) -> None:
        self.db.close()

    # --- state -------------------------------------------------------------------

    def get_state(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_state(self, key: str, value) -> None:
        self.db.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    # --- collecting ------------------------------------------------------------------

    def record_poll(self, source: str, ok: bool, fetched=0, new=0, gap=False, error: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO polls (ts, source, ok, fetched, new, gap, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now(), source, int(ok), fetched, new, int(gap), error),
        )

    def record_occurrence(self, sig, ts: int, bucket_start: int, raw: str) -> None:
        self.db.execute(
            """INSERT INTO signatures (id, level, logger, exception, endpoint, template, first_seen, last_seen, total_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
               ON CONFLICT(id) DO UPDATE SET
                 total_count = total_count + 1,
                 first_seen = MIN(first_seen, excluded.first_seen),
                 last_seen = MAX(last_seen, excluded.last_seen),
                 endpoint = CASE WHEN endpoint = '' THEN excluded.endpoint ELSE endpoint END""",
            (sig.id, sig.level, sig.logger, sig.exception, sig.endpoint, sig.template, ts, ts),
        )
        self.db.execute(
            """INSERT INTO observations (signature_id, bucket_start, count) VALUES (?, ?, 1)
               ON CONFLICT(signature_id, bucket_start) DO UPDATE SET count = count + 1""",
            (sig.id, bucket_start),
        )
        # The latest few lines, spread out in time: a new one replaces the oldest once SAMPLE_SPACING_SECONDS have
        # passed since the newest, so a burst does not replace them all and old lines (and what is in them) go by themselves
        kept, newest = self.db.execute("SELECT COUNT(*), MAX(ts) FROM samples WHERE signature_id = ?", (sig.id,)).fetchone()
        if kept < SAMPLES_PER_SIGNATURE or ts - newest >= SAMPLE_SPACING_SECONDS:
            self.db.execute(
                "INSERT INTO samples (signature_id, ts, message) VALUES (?, ?, ?)", (sig.id, ts, mask(raw)[:4000])
            )
            self.db.execute("DELETE FROM samples WHERE signature_id = ? AND id NOT IN (SELECT id FROM samples WHERE "
                            "signature_id = ? ORDER BY ts DESC, id DESC LIMIT ?)", (sig.id, sig.id, SAMPLES_PER_SIGNATURE))

    def record_telemetry(self, ts: int, api_instance_id: str | None, git_commit: str | None, values: list[tuple]) -> None:
        cur = self.db.execute(
            "INSERT INTO telemetry_snapshots (ts, api_instance_id, git_commit) VALUES (?, ?, ?)",
            (ts, api_instance_id, git_commit),
        )
        self.db.executemany(
            "INSERT INTO telemetry_values (snapshot_id, meter, type, tags, stat, value) VALUES (?, ?, ?, ?, ?, ?)",
            [(cur.lastrowid, *v) for v in values],
        )

    def last_deployment(self) -> sqlite3.Row | None:
        """The commit the instance said it ran the last time it answered (git_commit, first_seen, last_seen), running or not."""
        return self.db.execute("SELECT git_commit, first_seen, last_seen FROM deployments WHERE git_commit IS NOT NULL "
                               "ORDER BY id DESC LIMIT 1").fetchone()

    def running_deployment(self) -> sqlite3.Row | None:
        """The commit the instance runs now: its last deployment, but only if it answered in the last RUNNING_SECONDS.
        An instance that does not answer runs nothing, so Senti never says it runs the commit it ran before."""
        row = self.last_deployment()
        return row if row and now() - row["last_seen"] <= RUNNING_SECONDS else None

    def record_deployment(self, git_commit: str | None) -> None:
        if not COMMIT.fullmatch(git_commit or ""):  # e.g. "unknown", from an app that cannot tell which commit it runs
            return
        ts = now()
        last = self.db.execute("SELECT id, git_commit FROM deployments ORDER BY id DESC LIMIT 1").fetchone()
        if last and last["git_commit"] == git_commit:
            self.db.execute("UPDATE deployments SET last_seen = ? WHERE id = ?", (ts, last["id"]))
        else:
            self.db.execute(
                "INSERT INTO deployments (first_seen, last_seen, git_commit) VALUES (?, ?, ?)", (ts, ts, git_commit)
            )

    def record_metric_bucket(self, bucket_start: int, m: dict) -> None:
        self.db.execute(
            """INSERT OR REPLACE INTO metric_buckets (bucket_start, count, avg_ms, min_ms, max_ms, distinct_users,
               distinct_consumers, consent_calls, distinct_consents) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (bucket_start, int(m.get("count") or 0), m.get("average_response_time"), m.get("minimum_response_time"),
             m.get("maximum_response_time"), m.get("distinct_user_count"), m.get("distinct_consumer_count"),
             m.get("consent_call_count"), m.get("distinct_consent_count")),
        )

    def prune(self, retention_days: int) -> None:
        cutoff = now() - retention_days * 86400
        self.db.execute("DELETE FROM telemetry_snapshots WHERE ts < ?", (cutoff,))
        self.db.execute("DELETE FROM observations WHERE bucket_start < ?", (cutoff,))
        self.db.execute("DELETE FROM polls WHERE ts < ?", (cutoff,))
        self.db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))  # lines of problems not seen since
        self.db.execute("DELETE FROM metric_buckets WHERE bucket_start < ?", (cutoff,))
        self.db.execute("DELETE FROM analysis_runs WHERE started_at < ? AND status != 'running'", (cutoff,))

    def commit(self) -> None:
        self.db.commit()

    # --- findings, suggestions, feedback --------------------------------------------

    def upsert_finding(self, f: dict, origin: str | None = None) -> int:
        """Insert or update a finding by its key. Dismissed and fixed findings keep their status. `origin` is "code" for a finding about the service's code (held.py), kept once set."""
        trend = f["trend"]
        if trend not in TREND_WEIGHTS:
            raise ValueError(f"trend must be one of {sorted(TREND_WEIGHTS)}, not {trend!r}")
        if f["category"] not in CATEGORIES:
            raise ValueError(f"category must be one of {sorted(CATEGORIES)}, not {f['category']!r}")
        impact, effort, confidence = int(f["impact"]), int(f["effort"]), float(f["confidence"])
        if not (1 <= impact <= 5 and 1 <= effort <= 5 and 0 <= confidence <= 1):
            raise ValueError("impact and effort must be 1..5, confidence 0..1")
        ts = now()
        existing = self.db.execute("SELECT id, easy_to_attempt, obscurity_only, in_focus FROM findings WHERE key = ?",
                                   (f["key"],)).fetchone()
        easy_to_attempt = f.get("easy_to_attempt")  # left as judged before when the finding does not say
        if easy_to_attempt is not None and easy_to_attempt not in EASES:
            raise ValueError(f"easy_to_attempt must be one of {', '.join(EASES)}, not {easy_to_attempt!r}")
        easy_to_attempt = easy_to_attempt or (existing["easy_to_attempt"] if existing else None)
        obscurity_only = f.get("obscurity_only")  # the same
        obscurity_only = (int(bool(obscurity_only)) if obscurity_only is not None
                          else existing["obscurity_only"] if existing else None)
        in_focus = f.get("in_focus")  # the same
        in_focus = int(bool(in_focus)) if in_focus is not None else existing["in_focus"] if existing else None
        iso_control = control_of(f.get("iso_control"))  # None when not given: judged later, or kept as judged
        fields = (
            f["title"], f.get("summary"), f["category"], json.dumps(f.get("signature_ids", [])), f["evidence"], f["hypothesis"],
            json.dumps(f.get("files", [])), f["suggested_fix"], impact, confidence, effort, trend, easy_to_attempt,
            obscurity_only, in_focus,
            priority_of(impact, confidence, effort, trend, bool(f.get("signature_ids")), easy_to_attempt,
                        bool(obscurity_only), bool(in_focus), self.weights()),
        )
        if existing:
            self.db.execute(
                """UPDATE findings SET updated_at = ?, title = ?, summary = ?, category = ?, signature_ids = ?, evidence = ?,
                   hypothesis = ?, files = ?, suggested_fix = ?, impact = ?, confidence = ?, effort = ?, trend = ?,
                   easy_to_attempt = ?, obscurity_only = ?, in_focus = ?, priority = ?, origin = COALESCE(?, origin)
                   WHERE id = ?""",
                (ts, *fields, origin, existing["id"]),
            )
            if iso_control:
                self.db.execute("UPDATE findings SET iso_control = ? WHERE id = ?", (iso_control, existing["id"]))
            return existing["id"]
        # Its number, from the counter all instances share (numbers.py)
        number = numbers.take(self._highest())
        self.db.execute(
            """INSERT INTO findings (id, key, created_at, updated_at, title, summary, category, signature_ids, evidence,
               hypothesis, files, suggested_fix, impact, confidence, effort, trend, easy_to_attempt, obscurity_only,
               in_focus, priority, origin)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (number, f["key"], ts, ts, *fields, origin),
        )
        if iso_control:
            self.db.execute("UPDATE findings SET iso_control = ? WHERE id = ?", (iso_control, number))
        return number

    def set_ease(self, finding_id: int, easy_to_attempt: str, obscurity_only: bool) -> None:
        """Record how easy an attack using the problem is to attempt, and whether only obscurity protects it, and
        work its priority out again."""
        if easy_to_attempt not in EASES:
            raise ValueError(f"easy_to_attempt must be one of {', '.join(EASES)}, not {easy_to_attempt!r}")
        self.db.execute("UPDATE findings SET easy_to_attempt = ?, obscurity_only = ? WHERE id = ?",
                        (easy_to_attempt, int(obscurity_only), finding_id))
        self.rework_priorities(finding_id)

    def clear_in_focus(self) -> None:
        """Forget which findings were in focus (the focus changed), and work their priority out again."""
        changed = [r[0] for r in self.db.execute("SELECT id FROM findings WHERE in_focus IS NOT NULL").fetchall()]
        self.db.execute("UPDATE findings SET in_focus = NULL WHERE in_focus IS NOT NULL")
        for finding_id in changed:
            self.rework_priorities(finding_id)

    def rework_priorities(self, finding_id: int | None = None) -> None:
        """Work out again the priority of one finding, or of every finding (feature requests' and observations' rows
        have none), with the weights saved here."""
        weights = self.weights()
        rows = (self.db.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)) if finding_id is not None
                else self.db.execute("SELECT * FROM findings WHERE kind = 'finding'")).fetchall()
        for f in rows:
            self.db.execute("UPDATE findings SET priority = ? WHERE id = ?", (priority_of_row(f, weights), f["id"]))

    def weights(self) -> dict:
        """How much each part of a finding counts towards its priority here: as saved on the Settings page, else
        the defaults."""
        saved = (self.get_state(SCORING) or {}).get("weights", {})
        return {key: saved.get(key, default) for key, default in DEFAULT_WEIGHTS.items()}

    def set_weights(self, weights: dict, saved_at: int) -> None:
        """Keep new weights and work out every finding's priority again with them (feature requests' and
        observations' rows have none)."""
        self.set_state(SCORING, {"weights": weights, "saved_at": saved_at})
        self.rework_priorities()

    def findings(self, statuses: tuple[str, ...] | None = None, every_kind: bool = False) -> list[sqlite3.Row]:
        """Senti's findings (with `every_kind`, the feature requests' and observations' rows too)."""
        kind = "" if every_kind else "kind = 'finding'"
        if statuses:
            marks = ",".join("?" * len(statuses))
            return self.db.execute(
                f"SELECT * FROM findings WHERE status IN ({marks}) {'AND ' + kind if kind else ''} ORDER BY priority DESC",
                statuses).fetchall()
        return self.db.execute(f"SELECT * FROM findings {'WHERE ' + kind if kind else ''} ORDER BY priority DESC").fetchall()

    def add_feedback(self, finding_id: int, verdict: str, comment: str | None, snooze_days: int,
                     from_sentinel: bool = False) -> None:
        """`from_sentinel` marks a response Senti gives itself, which it does not learn from."""
        finding = self.db.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone()
        if not finding:
            raise ValueError(f"No finding with id {finding_id}")
        ts = now()
        self.db.execute(
            "INSERT INTO feedback (finding_id, ts, verdict, comment, previous_status, previous_snoozed_until, "
            "from_sentinel) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (finding_id, ts, verdict, comment, finding["status"], finding["snoozed_until"], int(from_sentinel)),
        )
        if verdict == COMMENT or verdict in GRADES:  # a rating says how much it matters, not that it is done
            return
        snoozed_until = ts + snooze_days * 86400 if verdict == "later" else None
        self.db.execute(
            "UPDATE findings SET status = ?, snoozed_until = ? WHERE id = ?", (verdict, snoozed_until, finding_id)
        )
        if verdict == "dismissed":
            for signature_id in json.loads(finding["signature_ids"]):
                self.set_signature_status(signature_id, "dismissed")
            self.unqueue_fix(finding_id)  # a dismissed finding is not fixed, so it leaves the Fix this queue

    def unqueue_fix(self, finding_id: int) -> None:
        """Take the finding out of the Fix this queue if it is waiting there (queued, or prepared in the background
        and not yet staged), throwing away any prepared fix. A fix being worked on, or already in the person's
        working tree, is left alone."""
        self.db.execute("UPDATE findings SET fix_status = NULL, fix = NULL, fix_front = NULL, fix_patch = NULL, "
                        "fix_base = NULL WHERE id = ? AND fix_status IN ('queued', 'ready')", (finding_id,))

    # --- what people noticed ------------------------------------------------------

    def add_noticed(self, text: str, attachment_name: str | None = None, attachment: str | None = None) -> int:
        """Record an observation from a person. The analyst looks into it on its next run."""
        if not text.strip():
            raise ValueError("Say what you noticed")
        number = numbers.take(self._highest())  # one set of numbers with findings and feature requests
        self.db.execute("INSERT INTO noticed (id, ts, text, attachment_name, attachment) VALUES (?, ?, ?, ?, ?)",
                        (number, now(), text.strip(), attachment_name or None, attachment or None))
        self.add_item_finding("observation", number, text)
        return number

    def noticed(self, unanswered_only: bool = False, limit: int = 50) -> list[sqlite3.Row]:
        """Observations from people, newest first, without their attachments (see noticed_one)."""
        where = "WHERE n.answered_at IS NULL" if unanswered_only else ""
        return self.db.execute(
            f"""SELECT n.id, n.ts, n.text, n.attachment_name, LENGTH(n.attachment) AS attachment_chars, n.answered_at,
                       n.finding_id, n.answer, f.key AS finding_key, f.title AS finding_title
                FROM noticed n LEFT JOIN findings f ON f.id = n.finding_id {where} ORDER BY n.id DESC LIMIT ?""",
            (limit,)).fetchall()

    def noticed_one(self, noticed_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM noticed WHERE id = ?", (noticed_id,)).fetchone()

    def answer_noticed(self, noticed_id: int, answer: str, finding: str | None = None) -> None:
        """Record what the analyst made of an observation: a sentence or two, and the finding (its id or key) it raised
        or updated, if any."""
        if not self.noticed_one(noticed_id):
            raise ValueError(f"No observation with id {noticed_id}")
        if not answer.strip():
            raise ValueError("Say what you found")
        finding_id = None
        if finding:
            row = self.db.execute("SELECT id FROM findings WHERE kind = 'finding' AND (id = ? OR key = ?)",
                                  (int(finding) if finding.isdigit() else -1, finding)).fetchone()
            if not row:
                raise ValueError(f"No finding {finding}")
            finding_id = row["id"]
        self.db.execute("UPDATE noticed SET answered_at = ?, answer = ?, finding_id = ? WHERE id = ?",
                        (now(), answer.strip(), finding_id, noticed_id))

    def undo_feedback(self, finding_id: int, within_seconds: int = UNDO_SECONDS) -> str:
        """Take back the latest feedback on a finding, given in the last `within_seconds`, and put the finding's
        status back as it was. Returns the verdict taken back. Not a dismissal (its signatures were dismissed too),
        nor what Senti recorded itself, nor what was recorded before Undo was possible."""
        row = self.db.execute("SELECT * FROM feedback WHERE finding_id = ? ORDER BY id DESC LIMIT 1",
                              (finding_id,)).fetchone()
        if not row or row["ts"] < now() - within_seconds:
            raise ValueError(f"Nothing to undo on #{finding_id} from the last {within_seconds // 60} minutes")
        if row["verdict"] == "dismissed" or row["previous_status"] is None \
                or (row["comment"] or "").startswith(("Fix this:", "Look again:")):
            raise ValueError(f"The latest feedback on #{finding_id} cannot be undone")
        self.db.execute("DELETE FROM feedback WHERE id = ?", (row["id"],))
        self.db.execute("UPDATE findings SET status = ?, snoozed_until = ? WHERE id = ?",
                        (row["previous_status"], row["previous_snoozed_until"], finding_id))
        return row["verdict"]

    def set_signature_status(self, signature_id: str, status: str) -> bool:
        cur = self.db.execute("UPDATE signatures SET status = ? WHERE id = ?", (status, signature_id))
        return cur.rowcount > 0

    def suggestions_since(self, ts: int) -> int:
        return self.db.execute("SELECT COUNT(*) FROM suggestions WHERE ts >= ?", (ts,)).fetchone()[0]

    def record_suggestion(self, finding_id: int, digest: str, ts: int) -> None:
        self.db.execute(
            "INSERT INTO suggestions (finding_id, ts, digest) VALUES (?, ?, ?)", (finding_id, ts, digest)
        )
        self.db.execute("UPDATE findings SET status = 'suggested' WHERE id = ?", (finding_id,))
