"""The Resilience score: how well a service's code resists careless changes, from 0 to 100, kept for each commit of
its checkout and always shown with its parts and its trend, never as a bare number.

It is made of four inputs. Each is scored from 0 to 100; the score is their weighted mean, of those that could be
measured (WEIGHTS):
- Careless-edit probes, which weigh most. Through Fix this's queue, after the findings and the parts of feature
  requests, Claude makes one small, plausible mistake in Senti's worktree, drawn from the service's own conventions
  (its CLAUDE.md, its guard tests, the kinds of bugs Senti has seen fixed there), and runs the checks that should catch
  it. Senti compiles the change itself, then always throws it away: a probe never reaches the person's checkout. The
  score is the share of the latest probes that a test or check caught. SENTINEL_PROBES_PER_DAY probes a day (0: none).
- SonarCloud's measures for the project: its reliability, security and maintainability ratings, duplicated lines and
  test coverage, read from SonarCloud rather than worked out again.
- Senti's own history of the service, over the last WINDOW_DAYS: how often the build broke and how long it took to
  pass again, files that kept producing findings, and allowlists (files named *allowlist*) that grew, a sign of a rule
  being worked around rather than followed.
- Cryptography: what in the code (not its tests) a quantum computer breaks or is weak already, and whether the
  post-quantum key exchange is seen (notes/cryptography.md says why). Found by pattern, so each place is listed to be
  checked by hand.

Senti also suggests what would make the code harder to break. A probe that gets through, or a kind of bug (classes.py)
fixed RECURRING times, becomes a feature request for a guard test or shared helper, planned by Claude and built only
when the person presses Go on the Feature requests page. At most SUGGESTIONS_PER_DAY a day, and never twice for the
same thing.

Measured every CHECK_SECONDS while `senti run` runs, in the first instance of each checkout and folder.
"""

import json
import logging
import re
import subprocess
import threading
from pathlib import Path

import httpx

from . import classes, fixer, sonar, wanted
from .analyst import run_claude
from .analyst import unavailable_reason as claude_unavailable
from .config import Config
from .context import service_context
from .store import Store, now

logger = logging.getLogger(__name__)

CHECK_SECONDS = 3600  # how often the score is measured
FIRST_CHECK_SECONDS = 120  # the first measure, soon after Senti starts
WEIGHTS = {"probes": 40, "sonar": 25, "history": 20, "cryptography": 15}
NAMES = {"probes": "Careless-edit probes", "sonar": "SonarCloud", "history": "Senti's history",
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
     "Use AES-GCM, which also detects tampering."),
    ("DES, Triple DES or RC4", 20, r"\"DES(ede)?[/\"]|\bRC4\b|ARCFOUR|des-ede3",
     "Use AES-GCM."),
    ("RSA with PKCS#1 v1.5 padding", 20, r"RSA/ECB/PKCS1Padding|PKCS1v15|Pkcs1v15Encrypt|RSA_PKCS1_PADDING",
     "Use OAEP for now, and plan to move to ML-KEM."),
    ("Data encrypted to an RSA public key", 15, r"RSA/ECB/OAEP|RSA/NONE/OAEP|Cipher\.getInstance\(\"RSA|Oaep(Padding|Sha)|RSA_PKCS1_OAEP",
     "A quantum computer breaks it, and recorded data can be decrypted later: move to ML-KEM with AES-GCM."),
    ("AES in CBC mode", 10, r"\"AES/CBC|aes-?(128|192|256)-?cbc|Cbc(Encryptor|Decryptor)",
     "Check that a MAC protects it, or use AES-GCM."),
    ("MD5 or SHA-1", 10, r"MessageDigest\.getInstance\(\"(MD5|SHA-?1)\"|hashlib\.(md5|sha1)\(|createHash\(['\"](md5|sha1)|\bMd5::|Sha1::new|DigestUtils\.(md5|sha1)",
     "Fine for a checksum; for anything about security use SHA-256 or better."),
)
POST_QUANTUM = r"X25519MLKEM768|prefer-post-quantum|ML-?KEM|mlkem"  # the post-quantum key exchange, configured
POST_QUANTUM_MISSING = 10
SONAR_METRICS = ("reliability_rating", "security_rating", "sqale_rating", "duplicated_lines_density", "coverage")
SONAR_NAMES = {"reliability_rating": "Reliability rating", "security_rating": "Security rating",
               "sqale_rating": "Maintainability rating", "duplicated_lines_density": "Duplicated lines",
               "coverage": "Test coverage"}
RATING_LETTERS = "ABCDE"

_progress: dict[tuple[str, int], dict] = {}  # (instance, probe id) being run → its progress
_lock = threading.Lock()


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
        return {"score": None, "why": f"{len(rows)} of the {PROBES_NEEDED} probes needed so far"}
    return {"score": round(100 * caught / len(rows)),
            "items": [{"name": "Caught", "value": f"{caught} of the latest {len(rows)}"}]}


def sonar_measures(project: str) -> dict[str, float]:
    data = sonar._get("measures/component", {"component": project, "metricKeys": ",".join(SONAR_METRICS)})
    return {m["metric"]: float(m["value"]) for m in data.get("component", {}).get("measures", []) if "value" in m}


def sonar_part(measures: dict[str, float]) -> dict:
    """SonarCloud's ratings (1 is A, 5 is E), duplicated lines and coverage, each scored from 0 to 100."""
    scores, items = [], []
    for metric in SONAR_METRICS:
        if metric not in measures:
            continue
        value = measures[metric]
        if metric.endswith("_rating"):
            scores.append((5 - value) / 4 * 100)
            shown = RATING_LETTERS[min(4, max(0, round(value) - 1))]
        elif metric == "duplicated_lines_density":
            scores.append(max(0.0, 100 - 5 * value))  # 20 % duplicated lines scores 0
            shown = f"{value:g} %"
        else:
            scores.append(value)
            shown = f"{value:g} %"
        items.append({"name": SONAR_NAMES[metric], "value": shown})
    if not scores:
        return {"score": None, "why": "SonarCloud has no measures for the project"}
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
    items = [{"name": "Build breaks", "value": f"{len(breaks)} in {WINDOW_DAYS} days"
              + (f", red for {sum(hours) / len(hours):.0f} hours on average" if hours else "")},
             {"name": f"Files with {RECURRING} or more findings", "value": str(len(recurring)),
              "places": [f"{p} ({n} findings)" for p, n in recurring[:PLACES_SHOWN]]},
             {"name": "Allowlists", "value": f"{grew} lines added in {WINDOW_DAYS} days" if lists else "none",
              "places": [f"{a['path']}: {a['then']} lines then, {a['now']} now" for a in lists if a["grew"]]}]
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
            items.append({"name": name, "value": f"{len(places)} place{'s' if len(places) != 1 else ''}. {advice}",
                          "places": places[:PLACES_SHOWN]})
    if not _seen(source, folder):
        score -= POST_QUANTUM_MISSING
        items.append({"name": "Post-quantum key exchange",
                      "value": "not seen in the code. It may be set where TLS ends, such as a load balancer: if not, "
                               "offer X25519MLKEM768."})
    else:
        items.append({"name": "Post-quantum key exchange", "value": "configured"})
    return {"score": max(0, score), "items": items}


def _seen(source: str, folder: str) -> bool:
    """Whether the post-quantum key exchange is named anywhere in the code at HEAD, configuration included."""
    out = subprocess.run(["git", "-C", source, "grep", "-qIE", POST_QUANTUM, "HEAD", "--", folder or "."],
                         capture_output=True, timeout=120)
    return out.returncode == 0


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
        parts = {"probes": probes_part(store)}
        if config.sonarcloud_project:
            try:
                parts["sonar"] = sonar_part(sonar_measures(config.sonarcloud_project))
            except (httpx.HTTPError, ValueError, KeyError) as e:
                parts["sonar"] = {"score": None, "why": f"Could not read SonarCloud: {e}"}
        else:
            parts["sonar"] = {"score": None, "why": "No SonarCloud project is set for the service"}
        parts["history"] = history_part(store, source, folder, at)
        parts["cryptography"] = cryptography_part(source, folder)
        score = combine(parts)
        store.db.execute("INSERT INTO resilience (git_commit, ts, committed_at, score, parts) VALUES (?, ?, ?, ?, ?) "
                         "ON CONFLICT(git_commit) DO UPDATE SET ts = excluded.ts, score = excluded.score, "
                         "parts = excluded.parts", (commit, at, committed_at, score, json.dumps(parts)))
        store.commit()
    finally:
        store.close()
    return {"git_commit": commit, "score": score, "parts": parts}


# --- careless-edit probes -----------------------------------------------------------------------------------------

def probe_unavailable(config: Config) -> str | None:
    """Why probes cannot run for this instance, or None if they can."""
    if config.probes_per_day <= 0:
        return "Turned off (SENTINEL_PROBES_PER_DAY=0)"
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
        f"2. Make the mistake with Edit, in one place, only in {', '.join(f'{worktree}/{d}' for d in toolchain.source_dirs)}. "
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
        "Reply with exactly these lines, in plain words, never quoting tool output, either\n"
        "Convention: <the rule the mistake breaks, in a few words, e.g. Request headers are read through the shared "
        "helper>\n"
        "Mistake: <one sentence: what you changed, and where>\n"
        "Files: <the paths you changed, relative to the worktree, separated by commas>\n"
        "Caught: yes: <the test or check that failed, and in a few words what it said>\n"
        "  or Caught: no: <the tests and checks you ran, which all passed>\n"
        "or\n"
        "Could not probe: <why, in a sentence>"
    )


def parse_probe(result: str | None) -> dict | None:
    """Claude's answer as {convention, mistake, files, caught, caught_by}, or None without one."""
    lines = {}
    for line in (result or "").splitlines():
        if m := re.match(r"^\s*(Convention|Mistake|Files|Caught):\s*(.*)$", line):
            lines[m[1]] = m[2].strip()
    if not {"Convention", "Mistake", "Caught"} <= lines.keys():
        return None
    caught = lines["Caught"].lower().startswith("yes")
    said = re.sub(r"^(yes|no)\s*:?\s*", "", lines["Caught"], flags=re.I)
    return {"convention": lines["Convention"][:200], "mistake": lines["Mistake"][:600],
            "files": [f.strip() for f in lines.get("Files", "").split(",") if f.strip()][:10],
            "caught": caught, "caught_by": said[:600]}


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
    key = (config.name, probe_id)
    with _lock:
        _progress[key] = {"started": now(), "step": "Starting"}

    def log(kind: str, text: str) -> None:
        if kind in ("tool", "sentinel"):
            with _lock:
                _progress[key]["step"] = text.splitlines()[0].replace(f"{Path(worktree).resolve()}/", "")[:200]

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
        if error and fixer.LIMIT.search(f"{error} {result or ''}"):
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
                      cost_usd=cost)
        if status == "missed":
            suggest(config, f"probe:{found['convention']}", guard_request(found))
        return status
    finally:
        with _lock:
            _progress.pop(key, None)


def progress(instance: str, probe_id: int) -> dict | None:
    with _lock:
        found = _progress.get((instance, probe_id))
        return dict(found) if found else None


# --- suggesting guards and helpers --------------------------------------------------------------------------------

def guard_request(found: dict) -> str:
    return (f"Add a guard that catches this careless mistake, which Senti's Resilience probe made and no test or check "
            f"caught. The convention: {found['convention']}. The mistake: {found['mistake']}"
            + (f" (in {', '.join(found['files'])})" if found["files"] else "") + ". "
            "Prefer a test that checks the whole codebase for the convention (as a lint or a guard test does) over a "
            "test of one place, and a shared helper where the code repeats by hand what one should do. Keep any list "
            "of exceptions short, and say in it why each is allowed.")


def class_request(bug_class: str, count: int) -> str:
    return (f"Add a guard against a kind of bug fixed {count} times so far: {bug_class}. Look at how those fixes were "
            "made, then add a test that checks the whole codebase for it (as a lint or a guard test does), or a shared "
            "helper that makes the right way the easy way, so that it cannot come back unnoticed. Keep any list of "
            "exceptions short, and say in it why each is allowed.")


def suggest(config: Config, key: str, text: str) -> int | None:
    """Add a feature request and start planning it, unless it was suggested before or one was suggested today."""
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
    try:
        wanted.start_planning(config, wanted_id)
    except ValueError as e:
        logger.warning("Could not plan feature request %s: %s", wanted_id, e)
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
    finally:
        store.close()
    for p in probes:
        p["files"] = json.loads(p["files"] or "[]")
        p["progress"] = progress(kept.name, p["id"]) if p["status"] == "running" else None
    latest = rows[0] if rows else None
    if latest:
        latest["parts"] = [{"key": k, "name": NAMES[k], "weight": WEIGHTS[k], **v}
                           for k, v in json.loads(latest["parts"]).items()]
    return {"instance": kept.name, "service": kept.service, "latest": latest,
            "trend": [{k: r[k] for k in ("git_commit", "ts", "committed_at", "score")} for r in reversed(rows)],
            "probes": probes, "probes_per_day": kept.probes_per_day, "probe_unavailable": probe_unavailable(kept),
            "weights": WEIGHTS, "window_days": WINDOW_DAYS}


# --- by itself ----------------------------------------------------------------------------------------------------

def check(config: Config) -> dict:
    """Measure the score, queue a probe when one is due, and suggest a guard for a recurring kind of bug."""
    measured = measure(config)
    if probe_due(config):
        queue_probe(config)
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
