"""The OBP-API endpoints a finding is about, each with its verb and full path and a link to its resource doc in API
Explorer II (SENTINEL_API_EXPLORER_URL in .env; no links without it, the endpoints are still shown).

Senti knows an endpoint only when OBP-API's own code declares it, so a link never points at something that is not one:
each version's folder (`code/api/v4_0_0`) declares its endpoints' resource docs with `nameOf(<name>)`, the verb, the
path after /obp/<version> and the summary. A finding is about an endpoint when its text names the operation id
(OBPv4.0.0-getBank), the verb and path, or, at a version the finding names (in its text or the folder of a file it
names), the endpoint's name or its summary ("Get Transaction Attribute By Id").
"""

import re
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote

API_FOLDER = "obp-api/src/main/scala/code/api"
VERSION_FOLDER = re.compile(r"code/api/v(\d+)_(\d+)_(\d+)/")
# A resource doc: nameOf(getBank), "GET", "/banks/BANK_ID", "Get Bank"; implementedInApiVersion may come before it
DECLARED = re.compile(r'nameOf\((\w+)\)\s*,\s*"(GET|POST|PUT|PATCH|DELETE)"\s*,\s*"([^"]+)"\s*,\s*"([^"]*)"')
OPERATION_ID = re.compile(r"\bOBPv(\d+\.\d+\.\d+)-(\w+)")
VERSION = re.compile(r"\bv(\d+\.\d+\.\d+)\b")
VERB_PATH = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[\w/{}.:-]+)")
FULL_PATH = re.compile(r"^/obp/v(\d+\.\d+\.\d+)(/.*)$")
NAME = re.compile(r"(?<![.\w])([a-z]\w{3,})\b")  # an identifier that is not a method call (.getBank)
MOST = 6  # endpoints shown for one finding
RECHECK_SECONDS = 60  # how often the checkout is looked at again for changed endpoints

class Index:
    """A checkout's endpoints, looked up by operation id, by verb and path, and by summary within each version."""

    def __init__(self, endpoints: list[dict]):
        self.endpoints = endpoints
        self.by_id = {(e["version"], e["name"]): e for e in endpoints}
        self.by_route: dict[tuple[str, str], list[dict]] = {}
        self.by_summary: dict[str, dict[str, list[dict]]] = {}  # by version, then by lower-case summary
        for e in endpoints:
            self.by_route.setdefault((e["verb"], e["path"]), []).append(e)
            if len(e["summary"].split()) > 1:  # one word ("Root") is too likely to be used in passing
                self.by_summary.setdefault(e["version"], {}).setdefault(e["summary"].lower(), []).append(e)
        self.summaries = {  # one pattern per version, the longest summaries first so the whole of one is found
            version: re.compile(r"\b(" + "|".join(re.escape(t) for t in sorted(found, key=len, reverse=True)) + r")\b")
            for version, found in self.by_summary.items()}


_cache: dict[str, tuple[str, Index]] = {}  # by checkout: the commit and changes it was read at, and its endpoints
_looked: dict[str, float] = {}  # by checkout: when it was last looked at
_lock = threading.Lock()


def index_of(source: str) -> Index:
    """Every endpoint OBP-API's code declares in the checkout: version, name, verb, path (after /obp/<version>) and
    summary. Read again only when the checkout's commit or its changed files differ, looked at once a minute at most."""
    folder = Path(source) / API_FOLDER
    if not folder.is_dir():
        return Index([])
    with _lock:
        if source in _cache and time.monotonic() - _looked.get(source, 0) < RECHECK_SECONDS:
            return _cache[source][1]
        _looked[source] = time.monotonic()
    state = subprocess.run(["git", "-C", source, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    state += subprocess.run(["git", "-C", source, "status", "--porcelain", "--", API_FOLDER], capture_output=True,
                            text=True).stdout
    with _lock:
        if source in _cache and _cache[source][0] == state:
            return _cache[source][1]
    found = []
    for file in sorted(folder.glob("v*_*_*/*.scala")):
        version = ".".join(file.parent.name[1:].split("_"))
        for name, verb, path, summary in DECLARED.findall(file.read_text(errors="replace")):
            found.append({"version": version, "name": name, "verb": verb, "path": path, "summary": summary.strip()})
    index = Index(found)
    with _lock:
        _cache[source] = (state, index)
    return index


def about(index: Index, finding: dict) -> list[dict]:
    """The endpoints a finding is about, at most MOST: those its title names first, then the others in the order its
    text first names them. Each says whether its title names it (`in_title`)."""
    title = str(finding.get("title") or "")
    text = " ".join([title, *(str(finding.get(k) or "") for k in ("summary", "evidence", "hypothesis", "suggested_fix"))])
    files = " ".join(finding.get("files") or [])
    versions = {".".join(m) for m in VERSION_FOLDER.findall(files)} | set(VERSION.findall(text))
    by_id, by_route = index.by_id, index.by_route
    hits: dict[tuple[str, str], int] = {}  # each endpoint, at where the text first names it

    def hit(e, at):
        hits[(e["version"], e["name"])] = min(at, hits.get((e["version"], e["name"]), at))

    for m in OPERATION_ID.finditer(text):
        if e := by_id.get((m.group(1), m.group(2))):
            hit(e, m.start())
    for m in VERB_PATH.finditer(text):
        path = m.group(2).rstrip(".,:;")
        if full := FULL_PATH.match(path):
            hit_at = [e for e in by_route.get((m.group(1), full.group(2)), []) if e["version"] == full.group(1)]
        else:
            hit_at = [e for e in by_route.get((m.group(1), path), []) if e["version"] in versions]
        for e in hit_at:
            hit(e, m.start())
    for m in NAME.finditer(text):
        for version in versions:
            if e := by_id.get((version, m.group(1))):
                hit(e, m.start())
    lowered = text.lower()
    for version in versions & set(index.summaries):
        for m in index.summaries[version].finditer(lowered):
            for e in index.by_summary[version][m.group(1)]:
                hit(e, m.start())
    in_title = {k for k, at in hits.items() if at < len(title)}
    shown = sorted(hits, key=lambda k: (k not in in_title, hits[k]))[:MOST]
    return [{**by_id[k], "in_title": k in in_title} for k in shown]


def links(source: str | None, finding: dict, explorer_url: str) -> list[dict]:
    """The endpoints a finding is about, for the page: verb and full path, operation id, and the API Explorer II link
    to its resource doc when SENTINEL_API_EXPLORER_URL is set."""
    if not source:
        return []
    shown = []
    for e in about(index_of(source), finding):
        operation_id = f"OBPv{e['version']}-{e['name']}"
        url = (f"{explorer_url.rstrip('/')}/operationid/{quote(operation_id)}?version=OBPv{e['version']}"
               if explorer_url else None)
        shown.append({"verb": e["verb"], "path": f"/obp/v{e['version']}{e['path']}", "operation_id": operation_id,
                      "summary": e["summary"], "in_title": e["in_title"], "url": url})
    return shown
