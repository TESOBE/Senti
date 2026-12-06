"""The important lines of code a finding names: for each `path:line` in its files and evidence, the lines around it,
read with git from the service's checkout, so the person sees the code without opening it.

They are read at the commit the evidence says the code was read at ("at a43682ef8"), where the line numbers hold,
else at the checkout's HEAD. Reading never touches the working tree.
"""

import re
import subprocess
from functools import lru_cache

PATH_LINE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.\w+):(\d+)(?:-(\d+))?")
COMMIT_IN_EVIDENCE = re.compile(r"\bat ([0-9a-f]{7,40})\b")
AROUND = 4  # lines shown before and after the line named
MOST_LINES = 30  # a range is cut to this many lines
MOST_PLACES = 6  # places shown for one finding


def _git(source: str, *args: str) -> str | None:
    out = subprocess.run(["git", "-C", source, *args], capture_output=True, text=True, timeout=30)
    return out.stdout if out.returncode == 0 else None


@lru_cache(maxsize=256)
def _resolve(source: str, ref: str) -> str | None:
    """The full commit `ref` names in the checkout, or None when it has no such commit."""
    out = _git(source, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return out.strip() if out else None


@lru_cache(maxsize=128)
def _file(source: str, commit: str, path: str) -> tuple[str, ...] | None:
    """The file's lines at `commit` (a full hash, so what is kept never goes stale)."""
    text = _git(source, "show", f"{commit}:{path}")
    return tuple(text.splitlines()) if text is not None else None


def places(texts: list[str]) -> list[tuple[str, int, int]]:
    """Each (path, first line, last line) named in `texts`, in order, without repeats."""
    seen, out = set(), []
    for text in texts:
        for m in PATH_LINE.finditer(text or ""):
            path, first = m.group(1), int(m.group(2))
            last = int(m.group(3)) if m.group(3) else first
            if (path, first, last) not in seen and first > 0 and last >= first:
                seen.add((path, first, last))
                out.append((path, first, last))
    return out


def lines_of(source: str, finding: dict) -> dict:
    """{commit, places: [{path, line, start, lines: [[number, text], ...]}]} for the finding's files and evidence;
    a place whose file is not in that commit is left out."""
    if not source:
        return {"commit": None, "places": []}
    named = COMMIT_IN_EVIDENCE.search(finding.get("evidence") or "")
    commit = (_resolve(source, named.group(1)) if named else None) or _resolve(source, "HEAD")
    if not commit:
        return {"commit": None, "places": []}
    files = finding.get("files") or []
    shown = []
    for path, first, last in places([*files, finding.get("evidence") or ""]):
        lines = _file(source, commit, path)
        if not lines or first > len(lines):
            continue
        start = max(1, first - AROUND)
        end = min(len(lines), last + AROUND, start + MOST_LINES - 1)
        shown.append({"path": path, "line": first, "last": last, "start": start,
                      "lines": [[n, lines[n - 1]] for n in range(start, end + 1)]})
        if len(shown) == MOST_PLACES:
            break
    return {"commit": commit[:12], "places": shown}
