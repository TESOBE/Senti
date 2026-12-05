"""Test coverage for the Resilience score: the share of the service's lines (not its tests) that its tests run.

SonarCloud's figure is used when it has one. Otherwise Senti measures it itself, through Fix this's queue after the
probes: it sets its worktree to the commit the person's checkout is at, runs the service's tests with coverage there
(the kind's toolchain says how, `Toolchain.coverage`), and reads the report it wrote outside the worktree. Nothing in
the project is changed for it: the JVM kinds get the JaCoCo agent through JAVA_TOOL_OPTIONS, Python gets pytest-cov
through `uv --with`, Go has coverage built in, Node apps use vitest's coverage, Rust needs cargo-llvm-cov. A test that
fails does not stop the measure: what ran is counted. At most once every SENTINEL_COVERAGE_HOURS, and only when the
commit has changed since the last measure.
"""

import json
import logging
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

from .config import Config
from .kinds import CoverageUnavailable as Unavailable
from .home import in_home
from .store import Store, now

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 3 * 3600  # OBP-API's whole suite takes a long time
SAID_CHARS = 1500  # the end of a failed run's output, kept to say why
# A file of tests, which coverage reports may list too: counted, they would raise the figure by testing themselves
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$|\.(test|spec)\.[cm]?[jt]sx?$")


# --- reading reports ----------------------------------------------------------------------------------------------

def _lines_of_files(per_file: dict[str, tuple[int, int]]) -> tuple[int, int]:
    """Covered and total lines over the files that are not tests."""
    kept = [counts for path, counts in per_file.items() if not TEST_FILE.search(path.replace("\\", "/"))]
    return sum(c for c, _ in kept), sum(t for _, t in kept)


def read_cobertura(path: Path) -> tuple[int, int]:
    """Cobertura XML (pytest-cov, coverage.py): each <class> lists its <line>s with their hits."""
    per_file: dict[str, tuple[int, int]] = {}
    for cls in ET.parse(path).getroot().iter("class"):
        lines = cls.findall("lines/line")
        covered, total = per_file.get(cls.get("filename", ""), (0, 0))
        per_file[cls.get("filename", "")] = (covered + sum(int(l.get("hits", "0")) > 0 for l in lines), total + len(lines))
    return _lines_of_files(per_file)


def read_jacoco(path: Path) -> tuple[int, int]:
    """JaCoCo XML: the report's own LINE counter, over the classes it was given (never the tests')."""
    for counter in ET.parse(path).getroot().findall("counter"):
        if counter.get("type") == "LINE":
            covered, missed = int(counter.get("covered", "0")), int(counter.get("missed", "0"))
            return covered, covered + missed
    return 0, 0


def read_lcov(path: Path) -> tuple[int, int]:
    """lcov (cargo-llvm-cov, vitest): per source file (SF:), lines found (LF:) and hit (LH:)."""
    per_file, current, found, hit = {}, "", 0, 0
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("SF:"):
            current, found, hit = line[3:], 0, 0
        elif line.startswith("LF:"):
            found = int(line[3:])
        elif line.startswith("LH:"):
            hit = int(line[3:])
        elif line == "end_of_record":
            per_file[current] = (hit, found)
    return _lines_of_files(per_file)


def read_istanbul_summary(path: Path) -> tuple[int, int]:
    """vitest's json-summary: per file, its lines' total and covered."""
    data = json.loads(path.read_text())
    return _lines_of_files({name: (int(v["lines"]["covered"]), int(v["lines"]["total"]))
                            for name, v in data.items() if name != "total"})


def read_go_profile(path: Path) -> tuple[int, int]:
    """go test -coverprofile: one line per block, file:start,end statements count. Statements, not lines: Go counts
    those. A block listed twice (by two packages' tests) counts as covered if either ran it."""
    blocks: dict[str, tuple[int, bool]] = {}
    for line in path.read_text(errors="replace").splitlines()[1:]:
        if not (m := re.match(r"(.+):(\d+\.\d+,\d+\.\d+) (\d+) (\d+)$", line)):
            continue
        key = f"{m[1]}:{m[2]}"
        blocks[key] = (int(m[3]), blocks.get(key, (0, False))[1] or int(m[4]) > 0)
    per_file: dict[str, tuple[int, int]] = {}
    for key, (statements, ran) in blocks.items():
        name = key.rsplit(":", 1)[0]
        covered, total = per_file.get(name, (0, 0))
        per_file[name] = (covered + (statements if ran else 0), total + statements)
    return _lines_of_files(per_file)


READERS = {"coverage.xml": read_cobertura, "jacoco.xml": read_jacoco, "lcov.info": read_lcov,
           "coverage-summary.json": read_istanbul_summary, "coverage.out": read_go_profile}


def read(out_dir: str) -> tuple[int, int, list[str]] | None:
    """Covered and total lines over every report in `out_dir` (a monorepo may write several), and the reports, or None
    when there is no report."""
    covered = total = 0
    found = []
    for path in sorted(Path(out_dir).rglob("*")):
        if reader := READERS.get(path.name):
            c, t = reader(path)
            covered, total = covered + c, total + t
            found.append(str(path.relative_to(out_dir)))
    return (covered, total, found) if found else None


# --- how each kind is measured ------------------------------------------------------------------------------------

def measure_in(worktree: str, toolchain, out_dir: str, log) -> tuple[int, int, list[str]]:
    """Run the kind's coverage commands in the worktree, writing into `out_dir`; covered and total lines and the
    reports. A failing test does not stop it; a run that writes no report raises Unavailable with the end of its
    output."""
    if not toolchain.coverage:
        raise Unavailable("Senti cannot measure test coverage for this kind of service yet")
    shutil.rmtree(out_dir, ignore_errors=True)
    Path(out_dir).mkdir(parents=True)
    said = ""
    for step in toolchain.coverage(worktree, toolchain.folder, out_dir):
        command = step() if callable(step) else step
        log("sentinel", "Senti runs " + " ".join(command)[:300])
        try:
            out = subprocess.run(command, cwd=worktree, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
        except FileNotFoundError as e:
            raise Unavailable(f"{e.filename} is not installed where Senti runs") from e
        except subprocess.TimeoutExpired as e:
            raise Unavailable(f"The tests took over {TIMEOUT_SECONDS // 3600} hours") from e
        said = (out.stdout + out.stderr).strip()[-SAID_CHARS:] or f"It stopped with exit code {out.returncode}"
    if not (found := read(out_dir)):
        raise Unavailable(f"The tests wrote no coverage report. The end of what they said:\n{said}")
    return found


# --- the queue ----------------------------------------------------------------------------------------------------

def unavailable(config: Config) -> str | None:
    """Why Senti cannot measure coverage for this instance, or None."""
    from . import fixer
    if config.coverage_hours <= 0:
        return "Senti does not measure coverage, because SENTINEL_COVERAGE_HOURS is 0 in .env"
    if reason := fixer.unavailable_reason(config):
        return reason
    if not fixer.toolchain_of(config).coverage:
        return f"Senti cannot measure test coverage for {config.kind} services yet"
    return None


def latest(store: Store) -> dict | None:
    row = store.db.execute("SELECT * FROM coverage_runs WHERE status IN ('done', 'failed') "
                           "ORDER BY done_at DESC, id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def current(store: Store) -> dict | None:
    row = store.db.execute("SELECT * FROM coverage_runs WHERE status IN ('queued', 'running') ORDER BY id LIMIT 1").fetchone()
    return dict(row) if row else None


def due(config: Config, head: str) -> bool:
    """Whether to measure again: none queued, the commit changed since the last measure, and that was at least
    SENTINEL_COVERAGE_HOURS ago."""
    if unavailable(config):
        return False
    store = Store(config.db_path)
    try:
        if current(store):
            return False
        last = store.db.execute("SELECT queued_at, git_commit FROM coverage_runs ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        store.close()
    return last is None or (last["git_commit"] != head and now() - last["queued_at"] >= config.coverage_hours * 3600)


def queue(config: Config) -> dict:
    """Queue a measure, unless one is queued or running already."""
    from . import fixer
    store = Store(config.db_path)
    try:
        if found := current(store):
            return {"queued": found["id"], "already": True}
        run_id = store.db.execute("INSERT INTO coverage_runs (queued_at, status) VALUES (?, 'queued')", (now(),)).lastrowid
        store.commit()
    finally:
        store.close()
    fixer.start(config)
    return {"queued": run_id}


def next_run(config: Config) -> int | None:
    store = Store(config.db_path)
    try:
        row = store.db.execute("SELECT id FROM coverage_runs WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
        return row[0] if row else None
    finally:
        store.close()


def record(config: Config, run_id: int, status: str, **columns) -> None:
    store = Store(config.db_path)
    try:
        sets = "".join(f", {k} = ?" for k in columns)
        store.db.execute(f"UPDATE coverage_runs SET status = ?, done_at = ?{sets} WHERE id = ?",
                         (status, now() if status in ("done", "failed") else None, *columns.values(), run_id))
        store.commit()
    finally:
        store.close()


def run(config: Config, run_id: int) -> str:
    """Measure coverage here and now, in Senti's worktree, which is clean after. Returns the run's status."""
    from . import fixer
    worktree, toolchain = config.fix_worktree, fixer.toolchain_of(config)
    out_dir = in_home(f"work/{config.name}/coverage")

    def log(kind: str, text: str) -> None:
        logger.info("Coverage of %s: %s", config.name, text.splitlines()[0][:200])

    commit = fixer.git(config.obp_api_source, "rev-parse", "HEAD")
    record(config, run_id, "running", started_at=now(), git_commit=commit)
    try:
        if problem := fixer.ready_worktree(config, log):
            record(config, run_id, "failed", said=problem[:SAID_CHARS])
            return "failed"
        covered, total, reports = measure_in(worktree, toolchain, out_dir, log)
    except Unavailable as e:
        record(config, run_id, "failed", said=str(e)[:SAID_CHARS])
        return "failed"
    finally:
        fixer.discard(worktree, toolchain)
    record(config, run_id, "done", covered=covered, total=total, reports=json.dumps(reports))
    logger.info("Test coverage of %s at %s: %s of %s lines", config.name, commit[:12], covered, total)
    from . import resilience  # it uses this module
    try:
        resilience.measure(config)  # the score shows it now, not at the next hourly measure
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
        logger.warning("Could not measure the Resilience score of %s after its coverage: %s", config.service, e)
    return "done"
