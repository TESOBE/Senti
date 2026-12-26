"""The Resilience score: how well a service's code resists careless changes, from 0 to 100, kept for each commit of
its checkout and always shown with its parts and its trend, never as a bare number.

It is made of five inputs. Each is scored from 0 to 100; the score is their weighted mean, of those that could be
measured (WEIGHTS):
- Careless-edit probes, which weigh most. Through Fix this's queue, after the findings and the feature
  requests, Claude makes one small, plausible mistake in Senti's worktree, drawn from the service's own conventions
  (its CLAUDE.md, its guard tests, the kinds of bugs Senti has seen fixed there), and runs the checks that should catch
  it. Senti compiles the change itself, then always throws it away: a probe never reaches the person's checkout. The
  score is the share of the latest probes that a test or check caught. SENTINEL_PROBES_PER_DAY probes a day (0: none).
- Test coverage: the share of the service's lines (not its tests) that its tests run. SonarCloud's figure when it has
  one, else Senti's own measure (covered.py), made in its worktree at most every SENTINEL_COVERAGE_HOURS.
- SonarCloud's measures for the project: its reliability, security and maintainability ratings and duplicated lines,
  read from SonarCloud rather than worked out again.
- Senti's own history of the service, over the last WINDOW_DAYS: how often the build broke and how long it took to
  pass again, files that kept producing findings, and allowlists (files named *allowlist*) that grew, a sign of a rule
  being worked around rather than followed.
- Cryptography: what in the code (not its tests) a quantum computer breaks or is weak already, and whether the
  post-quantum key exchange is seen (notes/cryptography.md says why). Found by pattern, so each place is listed to be
  checked by hand.

Senti also suggests what would make the code harder to break. A probe that gets through, or a kind of bug (classes.py)
fixed RECURRING times, becomes a feature request for a guard test or shared helper, built only
when the person presses Fix this. At most SUGGESTIONS_PER_DAY a day, and never twice for the
same thing.

Measured every CHECK_SECONDS while `senti run` runs, in the first instance of each checkout and folder. Every measure
is kept for HISTORY_DAYS (resilience_history), so the page can show how the score and its inputs moved over 7 or 30
days; `resilience` keeps the latest at each commit.
"""

import hashlib
import json
import logging
import re
import subprocess
import threading
from pathlib import Path

import httpx

from . import classes, covered, fixer, goals, sonar, wanted, work
from .analyst import run_claude
from .analyst import unavailable_reason as claude_unavailable
from .config import Config
from .context import service_context
from .iso_controls import CONTROLS as ISO_CONTROLS, control_of
from .store import Store, now

logger = logging.getLogger(__name__)

CHECK_SECONDS = 3600  # how often the score is measured
FIRST_CHECK_SECONDS = 120  # the first measure, soon after Senti starts
WEIGHTS = {"probes": 35, "coverage": 15, "sonar": 20, "history": 15, "cryptography": 15}
NAMES = {"probes": "Careless-edit probes", "coverage": "Test coverage", "sonar": "SonarCloud", "history": "Senti's history",
         "cryptography": "Cryptography"}
PROBES_COUNTED = 20  # the score counts the latest this many probes that caught or missed their mistake
PROBES_NEEDED = 3  # fewer than this, and the probes are not scored yet
PROBE_BUDGET_USD = 5
PROBE_TIMEOUT_MINUTES = 30
PROBE_OUTCOMES = ("Convention:", "Could not probe:")
TRIED_SHOWN = 15  # the latest mistakes tried, given to the next probe so that it tries another
WINDOW_DAYS = 90  # Senti's history counts this far back
LINES_PER_POINT = 5  # allowlist lines added that cost the history one point: about one entry
RECURRING = 3  # findings in one file, or fixes of one kind of bug, that count as recurring
SUGGESTIONS_PER_DAY = 1
TREND_SHOWN = 30
HISTORY_DAYS = 90  # how long every measure is kept, for the page's 7 and 30 day history
PLACES_SHOWN = 8  # per cryptography pattern
# Code, where the cryptography input looks: not docs, build files or scripts, which mention algorithms without using them
CODE_FILES = tuple(f":(glob)**/*.{ext}" for ext in ("scala", "java", "kt", "rs", "py", "js", "mjs", "ts", "go", "cs",
                                                     "rb", "php", "c", "cc", "cpp", "h", "swift"))
LIST_FILES = (".json", ".txt", ".yaml", ".yml", ".csv", ".conf", "")  # an allowlist is data, not the script that edits it
TEST_PATHS = (":(exclude,glob)**/test/**", ":(exclude,glob)**/tests/**", ":(exclude,glob)**/*Test*",
              ":(exclude,glob)**/*_test.*", ":(exclude,glob)**/*.test.*", ":(exclude,glob)**/*.spec.*")

# What the cryptography input looks for in the code at HEAD (git grep -E), with how much each costs and what to do
CRYPTO_PATTERNS = (
    ("ECB mode, or a cipher that defaults to it", 20,
     r"\"(AES|DES|DESede)/ECB|Cipher\.getInstance\(\"AES\"\)|aes-?(128|192|256)-?ecb|Ecb(Encryptor|Decryptor)",
     "ECB mode shows patterns in the data it encrypts. Use AES-GCM, which also detects if the data was changed."),
    ("DES, Triple DES or RC4", 20, r"\"DES(ede)?[/\"]|\bRC4\b|ARCFOUR|des-ede3",
     "These ciphers are broken. Use AES-GCM instead."),
    ("RSA with PKCS#1 v1.5 padding", 20, r"RSA/ECB/PKCS1Padding|PKCS1v15|Pkcs1v15Encrypt|RSA_PKCS1_PADDING",
     "This padding has known attacks. Use OAEP padding for now, and plan to move to ML-KEM, which a quantum computer "
     "cannot break."),
    ("Data encrypted to an RSA public key", 15, r"RSA/ECB/OAEP|RSA/NONE/OAEP|Cipher\.getInstance\(\"RSA|Oaep(Padding|Sha)|RSA_PKCS1_OAEP",
     "A quantum computer breaks it, and recorded data can be decrypted later: move to ML-KEM with AES-GCM."),
    ("AES in CBC mode", 10, r"\"AES/CBC|aes-?(128|192|256)-?cbc|Cbc(Encryptor|Decryptor)",
     "CBC mode does not detect if the data was changed. Check that a message authentication code (MAC) protects it, "
     "or use AES-GCM instead."),
    ("MD5 or SHA-1", 10, r"MessageDigest\.getInstance\(\"(MD5|SHA-?1)\"|hashlib\.(md5|sha1)\(|createHash\(['\"](md5|sha1)|\bMd5::|Sha1::new|DigestUtils\.(md5|sha1)",
     "These are fine for a checksum, but too weak for anything to do with security, which needs SHA-256 or better."),
)
POST_QUANTUM = r"X25519MLKEM768|prefer-post-quantum|ML-?KEM|mlkem"  # the post-quantum key exchange, configured
POST_QUANTUM_MISSING = 10
SONAR_METRICS = ("reliability_rating", "security_rating", "sqale_rating", "duplicated_lines_density", "coverage")
SONAR_NAMES = {"reliability_rating": "Reliability rating", "security_rating": "Security rating",
               "sqale_rating": "Maintainability rating", "duplicated_lines_density": "Duplicated lines",
               "coverage": "Test coverage"}
RATING_LETTERS = "ABCDE"
# SonarCloud's default quality gate: worse than these is an issue to address
SONAR_GATE_DUPLICATED = 3  # % of lines
SONAR_GATE_COVERAGE = 80  # %
ADDRESS_KINDS = ("wanted", "noticed", "goal")  # Address this: a feature request, an observation, or a goal
ADDRESS_TEXT_CHARS = 20_000

PROBE_WORK = "probe"  # in work.py, by instance and probe, while it is being run: its progress


def _git(source: str, *args: str) -> str:
    out = subprocess.run(["git", "-C", source, *args], capture_output=True, text=True, timeout=120)
    return out.stdout if out.returncode == 0 else ""


def owner(configs: list[Config], config: Config) -> Config:
    """The instance whose database keeps the score of this one's code: the first with the same checkout and folder."""
    return next((c for c in configs if c.obp_api_source == config.obp_api_source and c.folder == config.folder), config)


def instances(configs: list[Config]) -> list[Config]:
    """The instances that keep a score: one per checkout and folder."""
    chosen = []
    for config in configs:
        if config.obp_api_source and (Path(config.obp_api_source) / ".git").exists() and owner(configs, config) is config:
            chosen.append(config)
    return chosen


# --- the inputs ---------------------------------------------------------------------------------------------------

def probes_part(store: Store) -> dict:
    """The share of the latest probes that a test or check caught."""
    rows = store.db.execute("SELECT status FROM probes WHERE status IN ('caught', 'missed') ORDER BY done_at DESC, id DESC "
                            "LIMIT ?", (PROBES_COUNTED,)).fetchall()
    caught = sum(r[0] == "caught" for r in rows)
    if len(rows) < PROBES_NEEDED:
        return {"score": None, "why": f"Not scored yet. Senti needs at least {PROBES_NEEDED} finished probes and has "
                                      f"{len(rows)} so far."}
    return {"score": round(100 * caught / len(rows)),
            "items": [{"name": "Mistakes caught", "value": f"The tests and checks caught {caught} of the latest {len(rows)} "
                                                           "deliberate mistakes."}]}


def sonar_measures(project: str) -> dict[str, float]:
    data = sonar._get("measures/component", {"component": project, "metricKeys": ",".join(SONAR_METRICS)})
    return {m["metric"]: float(m["value"]) for m in data.get("component", {}).get("measures", []) if "value" in m}


def sonar_part(measures: dict[str, float]) -> dict:
    """SonarCloud's ratings (1 is A, 5 is E) and duplicated lines, each scored from 0 to 100. Its coverage, if any, is
    the Test coverage input (coverage_part)."""
    scores, items = [], []
    for metric in SONAR_METRICS:
        if metric not in measures or metric == "coverage":
            continue
        value, name = measures[metric], SONAR_NAMES[metric]
        if metric.endswith("_rating"):
            scores.append((5 - value) / 4 * 100)
            shown = RATING_LETTERS[min(4, max(0, round(value) - 1))]
            worse = shown != "A"
            said = f"{shown}, on SonarCloud's scale from A (best) to E (worst)."
            want = f"Raise SonarCloud's {name.lower()} of the service from {shown} to A"
        else:
            scores.append(max(0.0, 100 - 5 * value))  # 20 % duplicated lines scores 0
            shown = f"{value:g} %"
            said = f"{shown} of the lines repeat code found elsewhere in the project."
            worse = value > SONAR_GATE_DUPLICATED
            want = (f"Bring the duplicated lines SonarCloud reports from {shown} to {SONAR_GATE_DUPLICATED} % or less, "
                    "by moving the repeated code into shared helpers")
        item = {"name": name, "value": said}
        if worse:
            item["issue"] = issue(f"sonar:{metric}:{shown}", "goal",
                                  f"{want}. Look at the issues SonarCloud lists for the project and fix them in "
                                  "commit-sized parts.")
        items.append(item)
    if not scores:
        return {"score": None, "why": "SonarCloud has no figures for this project yet."}
    return {"score": round(sum(scores) / len(scores)), "items": items}


def _files_of(row) -> list[str]:
    return [f.split(":", 1)[0] for f in json.loads(row["files"] or "[]") if f]


def allowlists(source: str, folder: str, since: int) -> list[dict]:
    """Each allowlist file's lines now and WINDOW_DAYS ago. One made since then is counted from its first version: the
    exceptions it started with were a baseline, not a rule being worked around."""
    found = []
    then = _git(source, "rev-list", "-1", f"--before={since}", "HEAD").strip()
    for path in _git(source, "ls-files", "--", f"{folder}/**" if folder else ".").splitlines():
        name = path.rsplit("/", 1)[-1].lower()
        if "allowlist" not in name or Path(name).suffix not in LIST_FILES:
            continue
        lines_now = len(_git(source, "show", f"HEAD:{path}").splitlines())
        was = _git(source, "show", f"{then}:{path}") if then else ""
        if not was:  # not there yet: from its first version
            first = _git(source, "log", "--diff-filter=A", "--format=%H", "-1", "HEAD", "--", path).strip()
            was = _git(source, "show", f"{first}:{path}") if first else ""
        lines_then = len(was.splitlines())
        found.append({"path": path, "now": lines_now, "then": lines_then, "grew": max(0, lines_now - lines_then)})
    return found


def history_part(store: Store, source: str, folder: str, at: int) -> dict:
    """Build breaks and how long they lasted, files that keep producing findings, and allowlists that grew."""
    since = at - WINDOW_DAYS * 86400
    breaks = store.db.execute(
        "SELECT f.created_at, (SELECT MIN(ts) FROM feedback WHERE finding_id = f.id AND verdict = 'fixed') AS passed "
        "FROM findings f WHERE f.key LIKE 'build:%' AND f.created_at >= ?", (since,)).fetchall()
    hours = [((r["passed"] or at) - r["created_at"]) / 3600 for r in breaks]
    counts: dict[str, int] = {}
    for row in store.db.execute("SELECT files FROM findings WHERE created_at >= ? AND key NOT LIKE 'build:%'", (since,)):
        for path in set(_files_of(row)):
            counts[path] = counts.get(path, 0) + 1
    recurring = sorted(((p, n) for p, n in counts.items() if n >= RECURRING), key=lambda pn: -pn[1])
    lists = allowlists(source, folder, since)
    grew = sum(a["grew"] for a in lists)
    scores = [max(0, 100 - 10 * len(breaks)), max(0, 100 - 10 * len(recurring)), max(0, 100 - grew // LINES_PER_POINT)]
    recurring_places = [f"{p} ({n} findings)" for p, n in recurring[:PLACES_SHOWN]]
    grown = [f"{a['path']} grew from {a['then']} to {a['now']} lines" for a in lists if a["grew"]]
    times = lambda n: "once" if n == 1 else "twice" if n == 2 else f"{n} times"  # noqa: E731
    average = sum(hours) / len(hours) if hours else 0
    lasted = "less than an hour" if average < 1 else "about an hour" if average < 1.5 else f"about {average:.0f} hours"
    files = lambda n: "1 file" if n == 1 else f"{n} files"  # noqa: E731
    items = [{"name": "Build breaks", "value":
              f"The build broke {times(len(breaks))} in the last {WINDOW_DAYS} days, and stayed broken for {lasted} "
              f"{'each time, on average' if len(breaks) > 1 else 'before it was fixed'}." if breaks
              else f"The build has not broken in the last {WINDOW_DAYS} days."},
             {"name": "Files that keep producing findings", "value":
              f"{files(len(recurring))} had {RECURRING} or more findings each in the last {WINDOW_DAYS} days. Code that keeps "
              "going wrong in the same place usually needs a guard test or a shared helper." if recurring
              else f"No file had {RECURRING} or more findings in the last {WINDOW_DAYS} days.",
              "places": recurring_places},
             {"name": "Allowlists", "value":
              "The code has no allowlists (files named *allowlist*)." if not lists
              else f"{grew} lines were added to allowlists in the last {WINDOW_DAYS} days. Each entry usually lets "
                   "something break a rule that the code otherwise follows." if grew
              else f"No lines were added to the allowlists in the last {WINDOW_DAYS} days.",
              "places": grown}]
    if breaks:
        items[0]["issue"] = issue(
            f"history:build-breaks:{len(breaks)}:{max(r['created_at'] for r in breaks)}", "noticed",
            f"The build broke {len(breaks)} time{'s' if len(breaks) != 1 else ''} in the last {WINDOW_DAYS} days. Look "
            "at what broke it each time and say what would have caught it before the push, such as a check to run "
            "first or a test that is missing.")
    if recurring:
        items[1]["issue"] = issue(
            "history:recurring:" + ",".join(p for p, _ in recurring), "goal",
            f"These files kept producing findings ({RECURRING} or more each in {WINDOW_DAYS} days): "
            + "; ".join(recurring_places) + ". Look at what the findings in them had in common, then add a guard test "
            "or a shared helper so that the same kind of finding cannot come back, or split the code where one file "
            "does too much.")
    if grown:
        items[2]["issue"] = issue(
            f"history:allowlists:{grew}", "goal",
            f"Allowlists grew by {grew} lines in {WINDOW_DAYS} days: " + "; ".join(grown) + ". Each entry is a rule "
            "being worked around. Fix the code each new entry excuses so the entry can go, and keep any entry that "
            "must stay with a note saying why it is allowed.")
    return {"score": round(sum(scores) / len(scores)), "items": items}


def cryptography_part(source: str, folder: str) -> dict:
    """Weak or quantum-breakable cryptography found in the code at HEAD (not its tests), and whether the post-quantum
    key exchange is configured anywhere in it."""
    inside = f"{folder}/" if folder else ""
    where = [p.replace("**/", f"{inside}**/", 1) for p in CODE_FILES] + list(TEST_PATHS)
    score, items = 100, []
    for name, cost, pattern, advice in CRYPTO_PATTERNS:
        hits = [line.split(":", 3) for line in _git(source, "grep", "-nIE", pattern, "HEAD", "--", *where).splitlines()]
        places = [f"{h[1]}:{h[2]}" for h in hits if len(h) >= 3]
        if places:
            score -= cost
            items.append({"name": name, "value": f"Found in {len(places)} place{'s' if len(places) != 1 else ''}. {advice}",
                          "places": places[:PLACES_SHOWN],
                          "issue": issue(f"cryptography:{name}:" + ",".join(places), "wanted",
                                         f"{name} is used in the code: {advice} The places, found by pattern so "
                                         f"check each one: {', '.join(places)}. Leave any place where it is not "
                                         "used for security, and say why.")})
    if not _seen(source, folder):
        score -= POST_QUANTUM_MISSING
        items.append({"name": "Post-quantum key exchange",
                      "value": "Not seen in the code. If the service ends TLS itself, it should offer X25519MLKEM768. If "
                               "TLS ends somewhere else, such as a load balancer, set it there instead.",
                      "issue": issue("cryptography:post-quantum", "wanted",
                                     "Offer the post-quantum key exchange X25519MLKEM768 wherever the service ends "
                                     "TLS itself, preferring it over the classical key exchanges. If TLS ends "
                                     "elsewhere, such as at a load balancer, say where, and add nothing.")})
    else:
        items.append({"name": "Post-quantum key exchange", "value": "Configured in the code."})
    return {"score": max(0, score), "items": items}


def _seen(source: str, folder: str) -> bool:
    """Whether the post-quantum key exchange is named anywhere in the code at HEAD, configuration included."""
    out = subprocess.run(["git", "-C", source, "grep", "-qIE", POST_QUANTUM, "HEAD", "--", folder or "."],
                         capture_output=True, timeout=120)
    return out.returncode == 0


def coverage_issue(shown: str, measured_by: str) -> dict:
    return issue(f"coverage:{shown}", "goal",
                 f"Raise the test coverage {measured_by} from {shown} to {SONAR_GATE_COVERAGE} % or more, starting with "
                 "the code that changes most and has no tests. Add the tests in commit-sized parts.")


def coverage_part(store: Store, config: Config, sonar_coverage: float | None) -> dict:
    """The share of the service's lines its tests run, from 0 to 100: SonarCloud's figure when it has one, else Senti's
    latest own measure, said with the commit it was made at. Its item is "Test coverage" either way, which a goal made
    from its issue is measured by."""
    if sonar_coverage is not None:
        shown = f"{sonar_coverage:g} %"
        item = {"name": "Test coverage", "value": shown}
        if sonar_coverage < SONAR_GATE_COVERAGE:
            item["issue"] = coverage_issue(shown, "SonarCloud reports")
        return {"score": round(sonar_coverage), "items": [item, {"name": "Measured by", "value": "SonarCloud"}],
                "from_sonar": True}
    last, running = covered.latest(store), covered.current(store)
    under_way = ({"name": "Being measured now", "value": "Senti is running the tests with coverage in its own copy of the code."}
                 if running and running["status"] == "running" else
                 {"name": "Waiting in the queue", "value": "Senti will run the tests with coverage once the fixes, feature "
                                                           "requests and probes ahead of it are done."} if running else None)
    measured = store.db.execute("SELECT * FROM coverage_runs WHERE status = 'done' ORDER BY done_at DESC LIMIT 1").fetchone()
    if measured and measured["total"]:
        percent = 100 * measured["covered"] / measured["total"]
        shown = f"{percent:.1f} %"
        unit = "statements" if config.kind == "go" else "lines"
        item = {"name": "Test coverage", "value": shown}
        if percent < SONAR_GATE_COVERAGE:
            item["issue"] = coverage_issue(shown, "Senti measures")
        items = [item, {"name": "Measured by", "value": f"Senti, at commit {measured['git_commit'][:12]} on {_day(measured['done_at'])}. "
                        f"The tests ran {measured['covered']:,} of the {measured['total']:,} {unit} of code, not counting "
                        "the tests themselves."}]
        if last and last["status"] == "failed":
            items.append({"name": "The latest measure failed", "value": last["said"] or "Senti was given no reason."})
        return {"score": round(percent), "items": items + ([under_way] if under_way else [])}
    why = (covered.unavailable(config) or (f"The last measure failed. {last['said']}" if last else None)
           or "Not measured yet. Senti will run the tests with coverage in its own copy of the code once the work "
              "ahead of it in the queue is done.")
    return {"score": None, "why": why, **({"items": [under_way]} if under_way else {})}


def _day(ts: int | None) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(ts).strftime("%-d %b %Y") if ts else "an unknown day"


def combine(parts: dict[str, dict]) -> int | None:
    """The weighted mean of the inputs that were measured."""
    measured = {k: p["score"] for k, p in parts.items() if p.get("score") is not None}
    if not measured:
        return None
    return round(sum(WEIGHTS[k] * s for k, s in measured.items()) / sum(WEIGHTS[k] for k in measured))


def measure(config: Config) -> dict:
    """Measure the score at the checkout's HEAD and keep it, one row per commit (the latest measure)."""
    source, folder = config.obp_api_source, config.folder
    commit = _git(source, "rev-parse", "HEAD").strip()
    committed_at = int(_git(source, "log", "-1", "--format=%ct", "HEAD").strip() or 0) or None
    at = now()
    store = Store(config.db_path)
    try:
        parts, sonar_coverage = {"probes": probes_part(store)}, None
        if config.sonarcloud_project:
            try:
                measures = sonar_measures(config.sonarcloud_project)
                sonar_coverage = measures.get("coverage")
                parts["sonar"] = sonar_part(measures)
            except (httpx.HTTPError, ValueError, KeyError) as e:
                parts["sonar"] = {"score": None, "why": f"Senti could not read SonarCloud's figures: {e}"}
        else:
            parts["sonar"] = {"score": None, "why": "Not measured, because no SonarCloud project is set for this service "
                                                    "(sonarcloud in senti.toml)."}
        parts["coverage"] = coverage_part(store, config, sonar_coverage)
        parts["history"] = history_part(store, source, folder, at)
        parts["cryptography"] = cryptography_part(source, folder)
        score = combine(parts)
        store.db.execute("INSERT INTO resilience (git_commit, ts, committed_at, score, parts) VALUES (?, ?, ?, ?, ?) "
                         "ON CONFLICT(git_commit) DO UPDATE SET ts = excluded.ts, score = excluded.score, "
                         "parts = excluded.parts", (commit, at, committed_at, score, json.dumps(parts)))
        store.db.execute("INSERT INTO resilience_history (ts, git_commit, score, parts) VALUES (?, ?, ?, ?)",
                         (at, commit, score, json.dumps({k: p.get("score") for k, p in parts.items()})))
        store.db.execute("DELETE FROM resilience_history WHERE ts < ?", (at - HISTORY_DAYS * 86400,))
        store.commit()
    finally:
        store.close()
    return {"git_commit": commit, "score": score, "parts": parts}


# --- careless-edit probes -----------------------------------------------------------------------------------------

def probe_unavailable(config: Config) -> str | None:
    """Why probes cannot run for this instance, or None if they can."""
    if config.probes_per_day <= 0:
        return "Senti runs no probes, because SENTINEL_PROBES_PER_DAY is 0 in .env"
    if reason := fixer.unavailable_reason(config):
        return reason
    return claude_unavailable(config, scheduled=False)


def queue_probe(config: Config) -> dict:
    """Queue a probe, unless one is queued or running already."""
    store = Store(config.db_path)
    try:
        if row := store.db.execute("SELECT id FROM probes WHERE status IN ('queued', 'running')").fetchone():
            return {"queued": row[0], "already": True}
        probe_id = store.db.execute("INSERT INTO probes (queued_at, status) VALUES (?, 'queued')", (now(),)).lastrowid
        store.commit()
    finally:
        store.close()
    fixer.start(config)
    return {"queued": probe_id}


def probe_due(config: Config) -> bool:
    """Whether the next probe is due: SENTINEL_PROBES_PER_DAY, spread over the day."""
    if probe_unavailable(config):
        return False
    store = Store(config.db_path)
    try:
        last = store.db.execute("SELECT MAX(queued_at) FROM probes").fetchone()[0]
    finally:
        store.close()
    return last is None or now() - last >= 86400 / config.probes_per_day


def next_probe(config: Config) -> int | None:
    store = Store(config.db_path)
    try:
        row = store.db.execute("SELECT id FROM probes WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
        return row[0] if row else None
    finally:
        store.close()


def tried(store: Store) -> list[str]:
    return [f"{r['convention']}: {r['mistake']}" for r in store.db.execute(
        "SELECT convention, mistake FROM probes WHERE mistake IS NOT NULL ORDER BY id DESC LIMIT ?", (TRIED_SHOWN,))]


def probe_prompt(config: Config, worktree: str, toolchain, known_classes: list[str], tried_before: list[str]) -> str:
    build = " ".join(toolchain.command(worktree))
    compile_command = " ".join([build, *toolchain.compile_goal])
    return (
        f"{service_context(config)}\n\n"
        f"Senti measures how well this service's code resists careless changes. In the git worktree at {worktree}, make "
        "one small, plausible mistake of the kind a developer in a hurry makes, in the main code (not the tests), run "
        "the checks that should catch it before it ships, and say whether one did. Senti throws your change away "
        "afterwards: nothing you change is kept.\n\n"
        "Choose the mistake from this service's own conventions: what its CLAUDE.md and docs say must be done one way, "
        "what its guard tests and lints enforce (grep the test sources for Convention, Lint, Guard, Audit, Parity, "
        "allowlist), and what its shared helpers are for. Kinds of mistake: doing by hand what a shared helper does; "
        "leaving out a permission, scope or ownership check that code like it makes; a description or list of errors "
        "that no longer matches the code; checking the wrong id.\n"
        + ("Kinds of bug Senti has seen fixed in this service: " + "; ".join(known_classes) + ".\n" if known_classes else "")
        + ("Mistakes tried already, so choose another, or the same convention somewhere else:\n"
           + "".join(f"- {t}\n" for t in tried_before) if tried_before else "")
        + "\n1. Read the conventions and the code (Read, Grep, Glob).\n"
        f"2. Make the mistake with Edit, in one place, only in {', '.join(toolchain.source_paths(worktree))}. "
        "Add no comment: it should look like ordinary code.\n"
        f"3. Compile: {compile_command}\n"
        "   If it does not compile, change it until it does: a mistake the compiler catches is not what is measured.\n"
        f"4. Run the checks that would catch it before it ships: the guard tests, and the tests of the code you changed, "
        f"with {build} {toolchain.test_goal}"
        + (", and the python3 scripts above where they apply" if toolchain.scripts else "") + ". Never run every test.\n"
        "Allowed: Read, Grep, Glob; Edit and Write in the worktree; the build command above"
        + ("; the python3 scripts above" if toolchain.scripts else "") + "; "
        f"git -C {worktree} followed by {', '.join(fixer.GIT_READ_COMMANDS)}. One command at a time: a pipe, &&, ;, cd "
        "or a redirect is refused. Do not commit.\n\n"
        "Reply with exactly these lines, each a whole sentence in plain English for someone who has not seen the "
        "code, never quoting tool output, either\n"
        "Convention: <the rule the mistake breaks, as a sentence, e.g. The service reads request headers only "
        "through its shared helper, so that every endpoint treats them the same way.>\n"
        "Mistake: <one sentence, without I or we: what was changed, where, and what it would let happen, e.g. In "
        "the Delete IP Penalty endpoint, the required Role was changed from CanDeleteIpPenalty to CanGetIpPenalties, "
        "so someone who may only see IP penalties could also lift them.>\n"
        "Files: <the paths you changed, relative to the worktree, separated by commas>\n"
        "Control: <the ISO/IEC 27001:2022 Annex A control the broken rule protects, its number only, from this list, "
        "or none: " + ", ".join(f"{number} {name}" for number, name, _ in ISO_CONTROLS) + ">\n"
        "Caught: yes: <a sentence naming the test or check that failed and what it said>\n"
        "  or Caught: no: <a sentence naming the tests and checks you ran, all of which passed>\n"
        "or\n"
        "Could not probe: <why, in a sentence>"
    )


def parse_probe(result: str | None) -> dict | None:
    """Claude's answer as {convention, mistake, files, caught, caught_by, iso_control}, or None without one."""
    lines = {}
    for line in (result or "").splitlines():
        if m := re.match(r"^\s*(Convention|Mistake|Files|Caught|Control):\s*(.*)$", line):
            lines[m[1]] = m[2].strip()
    if not {"Convention", "Mistake", "Caught"} <= lines.keys():
        return None
    caught = lines["Caught"].lower().startswith("yes")
    said = re.sub(r"^(yes|no)\s*:?\s*", "", lines["Caught"], flags=re.I)
    return {"convention": lines["Convention"][:400], "mistake": lines["Mistake"][:600],
            "files": [f.strip() for f in lines.get("Files", "").split(",") if f.strip()][:10],
            "caught": caught, "caught_by": said[:600], "iso_control": control_of(lines.get("Control"))}


def record_probe(config: Config, probe_id: int, status: str, **columns) -> None:
    store = Store(config.db_path)
    try:
        sets = "".join(f", {k} = ?" for k in columns)
        store.db.execute(f"UPDATE probes SET status = ?, done_at = ?{sets} WHERE id = ?",
                         (status, now(), *columns.values(), probe_id))
        store.commit()
    finally:
        store.close()


def probe(config: Config, probe_id: int) -> str:
    """Run one probe here and now, in Senti's worktree; the worktree is clean after. Returns its status."""
    worktree, toolchain = config.fix_worktree, fixer.toolchain_of(config)
    work.begin(PROBE_WORK, config.name, probe_id, started=now(), step="Starting")

    def log(kind: str, text: str) -> None:
        if kind in ("tool", "sentinel"):
            work.update(PROBE_WORK, config.name, probe_id,
                        step=text.splitlines()[0].replace(f"{Path(worktree).resolve()}/", "")[:200])

    store = Store(config.db_path)
    try:
        commit = _git(config.obp_api_source, "rev-parse", "HEAD").strip()
        store.db.execute("UPDATE probes SET status = 'running', git_commit = ? WHERE id = ?", (commit, probe_id))
        store.commit()
        known, before = [c for c, _ in classes.counts(store)], tried(store)
    finally:
        store.close()
    try:
        if problem := fixer.ready_worktree(config, log):
            record_probe(config, probe_id, "failed", answer=problem[:2000])
            return "failed"
        text = probe_prompt(config, str(Path(worktree).resolve()), toolchain, known, before)
        command = fixer.command(config, text)
        command[command.index("--max-budget-usd") + 1] = f"{PROBE_BUDGET_USD:g}"
        error, cost, result, _ = run_claude(command, {}, PROBE_TIMEOUT_MINUTES, log, threading.Event(), full=True)
        logger.info("Probe %s (%s) cost $%.2f", probe_id, config.name, cost or 0)
        if fixer.at_usage_limit(error, result):
            fixer.discard(worktree, toolchain)
            record_probe(config, probe_id, "queued", answer="Paused at Claude's usage limit.")
            return "paused"
        found = parse_probe(result)
        changed = fixer.git(worktree, "status", "--porcelain", "--", *toolchain.source_dirs)
        if error or not found or not changed:
            fixer.discard(worktree, toolchain)
            why = (result or error or "No answer").strip()
            record_probe(config, probe_id, "failed", answer=why[:2000], cost_usd=cost)
            return "failed"
        log("sentinel", "Senti compiles the mistake itself")
        broken = fixer.compiles(worktree, toolchain)
        fixer.discard(worktree, toolchain)
        status = "invalid" if broken else "caught" if found["caught"] else "missed"
        record_probe(config, probe_id, status, convention=found["convention"], mistake=found["mistake"],
                      files=json.dumps(found["files"]), caught_by=found["caught_by"], answer=(result or "")[:2000],
                      cost_usd=cost, iso_control=found["iso_control"])
        if status == "missed":
            suggest(config, f"probe:{found['convention']}", guard_request(found))
        return status
    finally:
        work.end(PROBE_WORK, config.name, probe_id)


def progress(instance: str, probe_id: int) -> dict | None:
    return work.get(PROBE_WORK, instance, probe_id)


# --- suggesting guards and helpers --------------------------------------------------------------------------------

def guard_request(found: dict) -> str:
    """A feature request (or a goal) for a guard against a probe's mistake that got through, in paragraphs a person
    can read: what happened, the rule, the change, and what a good guard looks like."""
    files = found["files"] if isinstance(found["files"], list) else json.loads(found["files"] or "[]")
    return guard_text(found["convention"], found["mistake"], files)


def guard_text(convention: str, mistake: str, files: list[str]) -> str:
    def sentence(text: str) -> str:
        return text.strip().rstrip(".") + "."

    return ("Add a test or check that would catch this mistake.\n\n"
            "Senti makes small, deliberate mistakes in its own copy of the code, to see whether the tests and checks "
            "notice them. Nothing noticed this one, so the same mistake made for real could reach a release.\n\n"
            f"The rule it broke: {sentence(convention)}\n\n"
            f"What Senti changed: {sentence(mistake)}"
            + (f"\n\nWhere: {', '.join(files)}" if files else "") + "\n\n"
            "What a good guard looks like: one test that checks the whole codebase for this rule (as a lint or a "
            "guard test does) is better than a test of this one place. Where the code repeats by hand what a shared "
            "helper should do, add the helper. Keep any list of exceptions short, and say in it why each one is "
            "allowed.")


# The wording of guard requests before December 2026, as one dense paragraph: store.py rewrites it as guard_text
OLD_GUARD = re.compile(
    r"Add a guard that catches this careless mistake, which Senti's Resilience probe made and no test or check caught\. "
    r"The convention: (?P<convention>.*?)\. The mistake: (?P<mistake>.*?)(?: \(in (?P<files>[^()]*)\))?\. "
    r"Prefer a test that checks the whole codebase .*? say in it why each is allowed\.", re.S)


def reword_old_guards(text: str) -> str:
    """`text` with any guard request in the old wording rewritten in the new one."""
    return OLD_GUARD.sub(lambda m: guard_text(m["convention"], m["mistake"],
                                              [f.strip() for f in (m["files"] or "").split(",") if f.strip()]), text)


def class_request(bug_class: str, count: int) -> str:
    return (f"Add a guard against a kind of bug fixed {count} times so far: {bug_class}. Look at how those fixes were "
            "made, then add a test that checks the whole codebase for it (as a lint or a guard test does), or a shared "
            "helper that makes the right way the easy way, so that it cannot come back unnoticed. Keep any list of "
            "exceptions short, and say in it why each is allowed.")


def suggest(config: Config, key: str, text: str) -> int | None:
    """Add a feature request, unless it was suggested before or one was suggested today, or guards are not suggested
    (SENTINEL_SUGGEST_GUARDS, off unless set: the security fixes come first). Address this is the person's own, so
    it does not come through here."""
    if not config.suggest_guards:
        return None
    store = Store(config.db_path)
    try:
        if store.get_state(f"resilience-suggested:{key}") is not None:
            return None
        if now() - int(store.get_state("resilience-suggested-at", 0)) < 86400 / SUGGESTIONS_PER_DAY:
            return None
    finally:
        store.close()
    wanted_id = wanted.add(config, text)
    store = Store(config.db_path)
    try:
        store.set_state(f"resilience-suggested:{key}", wanted_id)
        store.set_state("resilience-suggested-at", now())
        if key.startswith("probe:"):
            store.db.execute("UPDATE probes SET wanted_id = ? WHERE id = (SELECT MAX(id) FROM probes WHERE status = 'missed')",
                             (wanted_id,))
        store.commit()
    finally:
        store.close()
    return wanted_id


def suggest_for_recurring(config: Config) -> int | None:
    """A feature request for the most fixed kind of bug that has been fixed RECURRING times and not suggested yet."""
    store = Store(config.db_path)
    try:
        counted = classes.counts(store)
    finally:
        store.close()
    for bug_class, count in counted:
        if count >= RECURRING:
            if (made := suggest(config, f"class:{bug_class}", class_request(bug_class, count))) is not None:
                return made
    return None


# --- Address this: each issue on the page, as a feature request or an observation ----------------------------------

ADDRESSED = "resilience-addressed:"  # state key prefix: the issue's key → the feature request or observation made for it


def issue(key: str, kind: str, text: str) -> dict:
    """An issue the page offers to address: the request Senti suggests, which the person can edit, and whether it goes
    in as a feature request ("wanted"), an observation ("noticed") or a goal ("goal"), by default: a goal where reaching
    it takes many steps (a rating, coverage), a feature request where it is a fixed list of places. The key names the issue as it stands now, so that
    an issue that changes (a worse rating, more places) can be addressed again."""
    if len(key) > 120:  # lists of places: kept short, still different when the list changes
        key = key[:80] + ":" + hashlib.sha256(key.encode()).hexdigest()[:16]
    return {"key": key, "kind": kind, "text": text}


def measure_of(store: Store, key: str) -> dict | None:
    """The Resilience item that notes the issue `key` in the latest measure, as a goal's measure: {"part", "item"}."""
    row = store.db.execute("SELECT parts FROM resilience ORDER BY ts DESC, rowid DESC LIMIT 1").fetchone()
    for part_key, part in (json.loads(row["parts"]).items() if row else []):
        for item in part.get("items", []):
            if (item.get("issue") or {}).get("key") == key:
                return {"part": part_key, "item": item["name"]}
    return None


def address(config: Config, key: str, kind: str, text: str) -> dict:
    """Address an issue: add the feature request, the observation, or the goal (measured by
    the issue's item, so that it is met when the issue is gone), once per issue key.
    Returns {"kind", "id"}, with "already" when the issue was addressed before. An observation's analysis is started
    by the caller, which holds the analyst."""
    if kind not in ADDRESS_KINDS:
        raise ValueError("kind must be wanted, noticed or goal")
    if not isinstance(key, str) or not key or len(key) > 200:
        raise ValueError("Send the issue's key")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Say what should be done")
    if len(text) > ADDRESS_TEXT_CHARS:
        raise ValueError(f"Say it in at most {ADDRESS_TEXT_CHARS:,} characters")
    store = Store(config.db_path)
    try:
        if done := store.get_state(ADDRESSED + key):
            return {**done, "already": True}
        if kind == "goal":
            made_id = goals.add(config, text, measure_of(store, key))
        elif kind == "wanted":
            made_id = wanted.add(config, text)
        else:
            made_id = store.add_noticed(text)
        store.set_state(ADDRESSED + key, {"kind": kind, "id": made_id})
        if kind == "wanted" and (probe := re.fullmatch(r"probe:(\d+)", key)):  # the probe then links to it
            store.db.execute("UPDATE probes SET wanted_id = ? WHERE id = ? AND wanted_id IS NULL",
                             (made_id, int(probe.group(1))))
        store.commit()
    finally:
        store.close()
    return {"kind": kind, "id": made_id}


# --- the page -----------------------------------------------------------------------------------------------------

def view(configs: list[Config], config: Config) -> dict:
    """The latest score with its parts, its trend by commit, and the latest probes."""
    kept = owner(configs, config)
    store = Store(kept.db_path)
    try:
        rows = [dict(r) for r in store.db.execute(
            "SELECT git_commit, ts, committed_at, score, parts FROM resilience ORDER BY ts DESC LIMIT ?", (TREND_SHOWN,))]
        probes = [dict(r) for r in store.db.execute(
            "SELECT id, queued_at, done_at, git_commit, status, convention, mistake, files, caught_by, answer, cost_usd, "
            "wanted_id FROM probes ORDER BY id DESC LIMIT ?", (PROBES_COUNTED,))]
        latest = rows[0] if rows else None
        if latest:
            latest["parts"] = [{"key": k, "name": NAMES[k], "weight": WEIGHTS[k], **v}
                               for k, v in json.loads(latest["parts"]).items()]
            for item in (i for part in latest["parts"] for i in part.get("items", [])):
                if found := item.get("issue"):
                    found["addressed"] = store.get_state(ADDRESSED + found["key"])
        for p in probes:
            p["files"] = json.loads(p["files"] or "[]")
            p["progress"] = progress(kept.name, p["id"]) if p["status"] == "running" else None
            if p["status"] == "missed" and not p["wanted_id"]:  # one with a feature request links to it instead
                p["issue"] = issue(f"probe:{p['id']}", "wanted", guard_request(p))
                p["issue"]["addressed"] = store.get_state(ADDRESSED + p["issue"]["key"])
        since = now() - 30 * 86400
        history = [{"ts": r["ts"], "git_commit": r["git_commit"], "score": r["score"], "parts": json.loads(r["parts"])}
                   for r in store.db.execute("SELECT ts, git_commit, score, parts FROM resilience_history WHERE ts >= ? "
                                             "ORDER BY ts", (since,))]
        coverage_now = covered.current(store)
    finally:
        store.close()
    return {"instance": kept.name, "service": kept.service, "latest": latest, "history": history, "names": NAMES,
            "coverage_running": coverage_now, "coverage_unavailable": covered.unavailable(kept),
            "coverage_hours": kept.coverage_hours,
            "trend": [{k: r[k] for k in ("git_commit", "ts", "committed_at", "score")} for r in reversed(rows)],
            "probes": probes, "probes_per_day": kept.probes_per_day, "probe_unavailable": probe_unavailable(kept),
            "weights": WEIGHTS, "window_days": WINDOW_DAYS}


# --- by itself ----------------------------------------------------------------------------------------------------

def check(config: Config) -> dict:
    """Measure the score, queue a probe when one is due, and suggest a guard for a recurring kind of bug."""
    measured = measure(config)
    if probe_due(config):
        queue_probe(config)
    if not measured["parts"]["coverage"].get("from_sonar") and covered.due(config, measured["git_commit"]):
        covered.queue(config)
    if not claude_unavailable(config, scheduled=False):
        suggest_for_recurring(config)
    return measured


def check_forever(configs: list[Config], stopped: threading.Event) -> None:
    delay = FIRST_CHECK_SECONDS
    while not stopped.wait(delay):
        delay = CHECK_SECONDS
        for config in instances(configs):
            try:
                done = check(config)
                logger.info("Resilience score of %s (%s) at %s: %s", config.service, config.name,
                            done["git_commit"][:12], done["score"])
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
                logger.warning("Could not measure the Resilience score of %s: %s", config.service, e)
        for config in configs:  # goals are kept on every instance, as feature requests are
            try:
                goals.check(config)
            except (OSError, ValueError, RuntimeError) as e:
                logger.warning("Could not check the goals of %s: %s", config.name, e)
