"""Source review: which OBP-API endpoints can be reached on the watched instances, in what order the analyst
reviews their code, and what it has reviewed.

Reachable, in order: endpoints that need no login, endpoints that need a login but no Role, endpoints whose Role
someone holds (GET /reachable-roles),
then endpoints whose Roles are unknown because the instance does not offer reachable-roles, and last
endpoints that need a Role nobody holds (someone may be granted it later). How often an endpoint is called does not matter here: for security what
counts is who can reach it.

What was reviewed is kept in one database for all instances (SENTINEL_SOURCE_DB), and survives restarts. What
is recorded is a unit of code: a whole file (by git blob), or for a file of more than BIG_FILE_LINES lines one
function in it, written `path#function` (by a hash of that function's code). A unit whose content has not
changed is never reviewed twice, whatever the commit or instance.
"""

import hashlib
import json
import logging
import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .config import Config
from .store import Store, now

logger = logging.getLogger(__name__)

SOURCE_DIR = "obp-api/src/main/scala"
REACH_EVERY_SECONDS = 86400  # resource docs are large: read them once a day, or when the commit changes
ENDPOINT_VAL = re.compile(r"\s*(lazy\s+)?val\s+\w+\s*:\s*(HttpRoutes|OBPEndpoint)\b")
TIERS = ("no login needed", "login but no Role needed", "Role held", "Roles unknown", "Role nobody holds")
REACH_FORMAT = 3  # bump when what a source's reach() stores changes, so it is fetched again (packs/obp/api_source.py)
BIG_FILE_LINES = 500  # bigger files are recorded per function read, not as a whole
DEFINITION = re.compile(r"\s*((override|private|protected|final|implicit|lazy)(\[\w.]+\])?\s+)*(def|val)\s+(?P<name>[\w$]+)")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reviewed_files (
    blob         TEXT PRIMARY KEY,         -- the unit's content: a git blob id, or code:<sha1> of one function
    path         TEXT NOT NULL,            -- the unit: a path, or path#function in a big file
    git_commit   TEXT NOT NULL,
    reviewed_at  INTEGER NOT NULL,
    operation_id TEXT NOT NULL             -- the endpoint it was read for
);
CREATE TABLE IF NOT EXISTS reviewed_endpoints (
    operation_id TEXT PRIMARY KEY,
    git_commit   TEXT NOT NULL,
    reviewed_at  INTEGER NOT NULL,
    files        TEXT NOT NULL             -- JSON object: unit -> its content (as in reviewed_files), as read
);
"""


# --- collecting: what each instance exposes --------------------------------------------

def reach_is_due(store: Store, git_commit: str | None) -> bool:
    reach = store.get_state("reach")
    return (not reach or reach.get("format") != REACH_FORMAT or reach["git_commit"] != git_commit
            or now() - reach["ts"] > REACH_EVERY_SECONDS)


# --- what was reviewed --------------------------------------------------------------------

class Reviews:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")  # the scanner, the page and the reviewer's commands share it
        self.db.executescript(SCHEMA)

    def endpoint(self, operation_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM reviewed_endpoints WHERE operation_id = ?", (operation_id,)).fetchone()

    def file(self, mark: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM reviewed_files WHERE blob = ?", (mark,)).fetchone()

    def last_review_of(self, unit: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM reviewed_files WHERE path = ? ORDER BY reviewed_at DESC LIMIT 1", (unit,)).fetchone()

    def functions_reviewed_in(self, path: str) -> list[str]:
        rows = self.db.execute("SELECT DISTINCT path FROM reviewed_files WHERE path LIKE ? ORDER BY path",
                               (path.replace("%", "") + "#%",)).fetchall()
        return [r["path"] for r in rows]

    def counts(self) -> dict:
        """How many files and functions (of big files) have been reviewed, in any version."""
        row = self.db.execute(
            """SELECT COUNT(DISTINCT CASE WHEN path NOT LIKE '%#%' THEN path END) AS files,
                      COUNT(DISTINCT CASE WHEN path LIKE '%#%' THEN path END) AS functions FROM reviewed_files""").fetchone()
        return {"files": row["files"], "functions": row["functions"]}

    def record(self, operation_id: str, git_commit: str, files: dict[str, str]) -> None:
        """files: unit -> its content mark (see mark_of), for every unit read for this endpoint."""
        ts = now()
        self.db.execute(
            "INSERT OR REPLACE INTO reviewed_endpoints (operation_id, git_commit, reviewed_at, files) VALUES (?, ?, ?, ?)",
            (operation_id, git_commit, ts, json.dumps(files, sort_keys=True)))
        for path, blob in files.items():
            if blob.startswith("code:") and "#" not in path:
                continue  # the endpoint's own block in its file: that code belongs to this endpoint only
            self.db.execute(
                "INSERT OR IGNORE INTO reviewed_files (blob, path, git_commit, reviewed_at, operation_id) VALUES (?, ?, ?, ?, ?)",
                (blob, path, git_commit, ts, operation_id))
        self.db.commit()

    def close(self) -> None:
        self.db.close()


# --- as text files, for a private git repo ----------------------------------------------------
# endpoints.jsonl and units.jsonl in SENTINEL_REVIEW_DIR: one line per endpoint and per unit, sorted, so a
# review changes or adds one line. Written after each review; read back when the database has fewer reviews
# (a new machine, a lost database). Senti never commits them.

def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(iso: str) -> int:
    return int(datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def _write_lines(path: Path, items: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(item, sort_keys=False) + "\n" for item in items))
    tmp.replace(path)  # whole or not at all


def export_reviews(reviews: Reviews, directory: str) -> None:
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    _write_lines(d / "endpoints.jsonl", [
        {"operation_id": r["operation_id"], "commit": r["git_commit"], "reviewed_at": _iso(r["reviewed_at"]),
         "units": json.loads(r["files"])}
        for r in reviews.db.execute("SELECT * FROM reviewed_endpoints ORDER BY operation_id")])
    _write_lines(d / "units.jsonl", [
        {"unit": r["path"], "content": r["blob"], "commit": r["git_commit"], "reviewed_at": _iso(r["reviewed_at"]),
         "for": r["operation_id"]}
        for r in reviews.db.execute("SELECT * FROM reviewed_files ORDER BY path, reviewed_at, blob")])


def import_reviews(reviews: Reviews, directory: str) -> int:
    """Read the files back into the database where they hold reviews it lacks or has older. Returns how many."""
    d, added = Path(directory), 0
    endpoints, units = d / "endpoints.jsonl", d / "units.jsonl"
    if endpoints.exists():
        for line in endpoints.read_text().splitlines():
            e = json.loads(line)
            row = reviews.endpoint(e["operation_id"])
            if not row or row["reviewed_at"] < _ts(e["reviewed_at"]):
                reviews.db.execute(
                    "INSERT OR REPLACE INTO reviewed_endpoints (operation_id, git_commit, reviewed_at, files) VALUES (?, ?, ?, ?)",
                    (e["operation_id"], e["commit"], _ts(e["reviewed_at"]), json.dumps(e["units"], sort_keys=True)))
                added += 1
    if units.exists():
        for line in units.read_text().splitlines():
            u = json.loads(line)
            added += reviews.db.execute(
                "INSERT OR IGNORE INTO reviewed_files (blob, path, git_commit, reviewed_at, operation_id) VALUES (?, ?, ?, ?, ?)",
                (u["content"], u["unit"], u["commit"], _ts(u["reviewed_at"]), u["for"])).rowcount
    reviews.db.commit()
    return added


def open_reviews(config: Config) -> Reviews:
    """The review database, with anything newer from the text files read in."""
    reviews = Reviews(config.source_db_path)
    if added := import_reviews(reviews, config.review_dir):
        logger.info("Read %s reviews from %s", added, config.review_dir)
    return reviews


# --- git ------------------------------------------------------------------------------------

def _git(source: str, *args: str) -> str | None:
    out = subprocess.run(["git", "-C", source, *args], capture_output=True, text=True, timeout=30)
    return out.stdout.strip() if out.returncode == 0 else None


def head_commit(source: str) -> str:
    """The commit to read: the checkout's HEAD, assumed to be the latest develop. Read with git show, so the
    working tree is never touched; nothing is fetched."""
    return _git(source, "rev-parse", "HEAD") or "HEAD"


def blob_of(source: str, commit: str, path: str) -> str | None:
    return _blob_at(source, commit, path) if FULL_SHA.fullmatch(commit) else _git(source, "rev-parse", f"{commit}:{path}")


FULL_SHA = re.compile(r"[0-9a-f]{40}")  # a commit's content never changes, so what is read at one can be kept


@lru_cache(maxsize=20000)
def _blob_at(source: str, commit: str, path: str) -> str | None:
    return _git(source, "rev-parse", f"{commit}:{path}")


@lru_cache(maxsize=64)
def _show(source: str, commit: str, path: str) -> str | None:
    return _git(source, "show", f"{commit}:{path}")


def _code(lines: list[str]) -> str:
    # only a label for finding a function's review again, never a secret
    return "code:" + hashlib.sha1("\n".join(lines).encode(), usedforsecurity=False).hexdigest()


def function_code(text: str, name: str) -> list[str] | None:
    """The lines of every `def name` / `val name` in a file (overloads together), or None if there is none.
    A definition ends at the next line indented as much or less, except a closing `)`, `}` or `]`."""
    lines, found = text.splitlines(), []
    for i, line in enumerate(lines):
        m = DEFINITION.match(line)
        if not m or m["name"] != name:
            continue
        indent = len(line) - len(line.lstrip())
        end = i + 1
        while end < len(lines):
            stripped = lines[end].lstrip()
            depth = len(lines[end]) - len(stripped)
            if stripped and (depth < indent or (depth == indent and not stripped.startswith((")", "}", "]")))):
                break
            end += 1
        while not lines[end - 1].strip():  # blank lines after it belong to no one
            end -= 1
        found += lines[i:end]
    return found or None


def mark_of(source: str, commit: str, unit: str, operation_id: str = "") -> tuple[str | None, str | None]:
    """What says whether a unit read for an endpoint has changed, or why it cannot be recorded. Kept per commit: the
    page's review progress asks it for every unit of every endpoint, each time it is opened."""
    if FULL_SHA.fullmatch(commit):
        return _mark_at(source, commit, unit, operation_id)
    return _mark(source, commit, unit, operation_id)


@lru_cache(maxsize=20000)
def _mark_at(source: str, commit: str, unit: str, operation_id: str) -> tuple[str | None, str | None]:
    return _mark(source, commit, unit, operation_id)


def _mark(source: str, commit: str, unit: str, operation_id: str = "") -> tuple[str | None, str | None]:
    """What says whether a unit read for an endpoint has changed, or why it cannot be recorded.

    `path#function`: that function's code. A plain path: the file's git blob, except the file the endpoint
    is defined in (only the endpoint's own block counts: from its `val` to the next endpoint's) and a big
    file (which has to be given per function)."""
    path, _, name = unit.partition("#")
    text = _show(source, commit, path)
    if text is None:
        return None, f"{path} is not in commit {commit[:12]}"
    if name:
        code = function_code(text, name)
        return (_code(code), None) if code else (None, f"{path} has no def or val {name}")
    lines = text.splitlines()
    function = operation_id.rpartition("-")[2]
    if function and f"nameOf({function})" in text:
        start = next((i for i, line in enumerate(lines) if re.match(rf"\s*(lazy\s+)?val\s+{re.escape(function)}\b", line)), None)
        if start is not None:
            end = next((i for i in range(start + 1, len(lines)) if ENDPOINT_VAL.match(lines[i])), len(lines))
            return _code(lines[start:end]), None
    if len(lines) > BIG_FILE_LINES:
        return None, f"{path} has {len(lines)} lines: give the functions read in it, as {path}#name"
    return blob_of(source, commit, path), None


def handler_files(source: str, commit: str, operation_id: str) -> list[str]:
    """Where the endpoint is defined: the files that name its function in a ResourceDoc."""
    version, _, function = operation_id.rpartition("-")
    out = _git(source, "grep", "-l", "-F", f"nameOf({function})", commit, "--", SOURCE_DIR)
    files = [line.split(":", 1)[1] for line in (out or "").splitlines()]
    # The same function name is in several versions' files (root, for one): keep the endpoint's own version's
    package = "/" + version[version.find("v"):].replace(".", "_") + "/"  # OBPv5.1.0 -> /v5_1_0/, BGv1.3 -> /v1_3/
    return [f for f in files if package in f] or files


# --- the queue --------------------------------------------------------------------------------

def tier_of(endpoint: dict, held: list[str] | None) -> int:
    if not endpoint["roles"]:
        return 1 if endpoint["login"] else 0
    if held is None:
        return 3
    return 2 if set(endpoint["roles"]) & set(held) else 4


def reachable(configs: list[Config]) -> dict[str, dict]:
    """Every endpoint any instance serves, with its best tier and where it was seen."""
    out: dict[str, dict] = {}
    for config in configs:
        store = Store(config.db_path)
        try:
            reach = store.get_state("reach")
        finally:
            store.close()
        if not reach or reach.get("format") != REACH_FORMAT:
            continue
        for op, endpoint in reach["endpoints"].items():
            tier = tier_of(endpoint, reach["roles"])
            e = out.setdefault(op, {"operation_id": op, "tier": tier, "instances": [], "source": config.obp_api_source})
            if tier < e["tier"]:
                e.update(tier=tier, source=config.obp_api_source)
            e["instances"].append(config.name)
    return out


def changed_files(reviews: Reviews, e: dict, commit: str | None = None) -> list[str] | None:
    """None if never reviewed; else the files read for it whose content is different now (at `commit`, by default the
    checkout's HEAD)."""
    row = reviews.endpoint(e["operation_id"])
    if not row:
        return None
    commit = commit or head_commit(e["source"])
    return [unit for unit, mark in json.loads(row["files"]).items()
            if mark_of(e["source"], commit, unit, e["operation_id"])[0] != mark]


def progress(configs: list[Config], reviews: Reviews, recent: int = 8) -> dict:
    """For the web page: how many endpoints are reviewed, overall and per tier, the latest reviews, and per
    instance what was scanned: its API versions, endpoints and how many Roles are held there."""
    tiers = [{"label": label, "total": 0, "reviewed": 0} for label in TIERS]
    heads: dict[str, str] = {}  # each checkout's HEAD, read once, not once per endpoint
    for e in sorted(reachable(configs).values(), key=lambda e: e["operation_id"]):  # one version's files together
        tiers[e["tier"]]["total"] += 1
        if e["source"] not in heads:
            heads[e["source"]] = head_commit(e["source"])
        if changed_files(reviews, e, heads[e["source"]]) == []:
            tiers[e["tier"]]["reviewed"] += 1
    rows = reviews.db.execute(
        "SELECT operation_id, git_commit, reviewed_at FROM reviewed_endpoints ORDER BY reviewed_at DESC LIMIT ?",
        (recent,)).fetchall()
    return {"total": sum(t["total"] for t in tiers), "reviewed": sum(t["reviewed"] for t in tiers), **reviews.counts(),
            "tiers": [t for t in tiers if t["total"]], "recent": [dict(r) for r in rows],
            "instances": [scanned(config) for config in configs if not config.is_app]}


def scanned(config: Config) -> dict:
    store = Store(config.db_path)
    try:
        reach = store.get_state("reach")
    finally:
        store.close()
    if not reach or reach.get("format") != REACH_FORMAT:
        return {"name": config.name, "listed_at": None}
    return {"name": config.name, "listed_at": reach["ts"], "git_commit": reach["git_commit"],
            "versions": reach["versions"], "endpoints": len(reach["endpoints"]),
            "roles": len(reach["roles"]) if reach["roles"] is not None else None}


def next_endpoints(configs: list[Config], reviews: Reviews, n: int) -> tuple[list[dict], int, int]:
    """The next n endpoints to review, with how many endpoints there are and how many are reviewed."""
    endpoints = sorted(reachable(configs).values(), key=lambda e: (e["tier"], e["operation_id"]))
    picked, reviewed = [], 0
    heads: dict[str, str] = {}
    for e in endpoints:
        if e["source"] not in heads:
            heads[e["source"]] = head_commit(e["source"])
        changed = changed_files(reviews, e, heads[e["source"]])
        if changed == []:
            reviewed += 1
            continue
        if len(picked) < n:
            commit = head_commit(e["source"])
            picked.append({**e, "read_at": commit, "changed": changed,
                           "handlers": handler_files(e["source"], commit, e["operation_id"])})
    return picked, len(endpoints), reviewed
