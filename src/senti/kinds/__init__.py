"""Kinds: what a service's code is. A kind says how its log lines read (signatures.py), what every AI run is told
about that kind of code (its notes, context.py), what to look for when tracing where a problem came from (history.py),
and how a fix is made and checked (its toolchain, fixer.py). What Senti learns from the person's responses is kept per
kind (preferences.py).

Each general kind is a module here; a pack adds its own (packs/obp: obp-api). sveltekit, vue-express and scala-http4s
take the OBP log format for now, which the OBP apps of those kinds need for their signature ids to stay the same;
spring-boot has its own (Logback's default layout), rust-tracing reads JSON lines, python reads the logging
module's lines as Senti writes them, and go reads the standard log package's lines.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

NOTES = Path(__file__).parent / "notes"


@dataclass(frozen=True)
class LogFormat:
    """How to read a kind's log lines (signatures.py)."""

    line: re.Pattern  # groups ts, thread, logger and body; a line that does not match is a plain message
    exceptions: tuple[re.Pattern, ...]  # group 1 is an exception's name; each is tried in turn, on detail then message
    path: re.Pattern  # a request path in a line: kept as the endpoint, and generalised in the template
    path_kept: int  # how many leading path segments are kept as they are: ['', 'obp', 'v5.1.0'] is 3
    structured: Callable[[str], dict | None] | None = None  # for a line that is data (JSON): its ts, thread, logger,
    # message and detail as text, or None if the line is not of this kind, which then goes by `line`


@dataclass(frozen=True)
class Toolchain:
    """How a fix is made and checked in this kind of code (fixer.py). Paths are relative to the worktree, Senti's own
    git worktree of the checkout. `source_dirs`, `copied` and `fix_notes` may say {folder}, the service's folder in
    its checkout (as in a monorepo), which `at` fills in."""

    build: Callable[[str, str], list[str]]  # the build command for a worktree and the service's folder, without its goal
    compile_goal: tuple[str, ...]  # added to the build command: compiles (or checks) the main and the test code
    test_goal: str  # added to the build command in the prompt: runs only the named tests
    source_dirs: tuple[str, ...]  # what a fix may change
    files: tuple[str, ...] = ()  # single files outside them a fix may change too, such as the release notes
    scripts: tuple[str, ...] = ()  # scripts in the worktree a fix may run with python3
    copied: tuple[str, ...] = ()  # git-ignored files the build needs, copied from the checkout (glob patterns)
    fix_notes: str = ""  # rules for a fix in this kind of code, for the prompt; {worktree} is filled in
    prepare: Callable[[str], list[str] | None] | None = None  # what to run in the worktree before each fix, if anything
    # The commands that run the tests with coverage, for a worktree, the service's folder and the folder the report
    # goes in (outside the worktree), changing nothing in the project; None: Senti cannot measure coverage yet (covered.py)
    coverage: Callable[[str, str, str], list] | None = None  # each a command, or a function giving one when its turn comes
    folder: str = ""  # the service's folder in its checkout, "" at the top: set by `at`

    def at(self, folder: str) -> "Toolchain":
        """This toolchain for a service whose code is in `folder` of its checkout ("" for the top)."""
        def inside(path: str) -> str:
            # "." for the folder itself at the top of the checkout: git refuses an empty path
            return path.replace("{folder}", folder).strip("/") or "."

        folder = folder.strip("/")
        # In the notes, {folder} may be followed by a / (a path in it) or not ({worktree}/{folder}, the folder itself)
        notes = self.fix_notes.replace("{folder}/", f"{folder}/" if folder else "")
        notes = notes.replace("/{folder}", f"/{folder}" if folder else "").replace("{folder}", folder)
        return replace(self, folder=folder, source_dirs=tuple(inside(d) for d in self.source_dirs),
                       files=tuple(inside(f) for f in self.files),
                       copied=tuple(inside(c) for c in self.copied), fix_notes=notes)

    def source_paths(self, worktree: str) -> list[str]:
        """The folders a fix may change, as full paths in `worktree` (the worktree itself for ".")."""
        return [worktree if d == "." else f"{worktree}/{d}" for d in self.source_dirs]

    def command(self, worktree: str) -> list[str]:
        """The build command for the service in `worktree`, without its goal."""
        return self.build(worktree, self.folder)


def in_folder(worktree: str, folder: str) -> str:
    """The service's folder in a worktree: the worktree itself when the service is at the top."""
    return f"{worktree}/{folder}" if folder else worktree


class CoverageUnavailable(Exception):
    """Test coverage cannot be measured here, with what would make it possible."""


JACOCO_VERSION = "0.8.12"


def jacoco_jars() -> tuple[str, str]:
    """JaCoCo's agent and command line jars from the local Maven repository: Senti's Maven is offline."""
    base = Path.home() / ".m2" / "repository" / "org" / "jacoco"
    agent = sorted(base.glob("org.jacoco.agent/*/org.jacoco.agent-*-runtime.jar"))
    cli = sorted(base.glob("org.jacoco.cli/*/org.jacoco.cli-*-nodeps.jar"))
    if not agent or not cli:
        raise CoverageUnavailable(
            "JaCoCo is not in the local Maven repository, and Senti's Maven is offline. Fetch it once with "
            f"mvn dependency:get -Dartifact=org.jacoco:org.jacoco.agent:{JACOCO_VERSION}:jar:runtime and "
            f"mvn dependency:get -Dartifact=org.jacoco:org.jacoco.cli:{JACOCO_VERSION}:jar:nodeps")
    return str(agent[-1]), str(cli[-1])


def jvm_coverage(build: Callable[[str, str], list[str]]) -> Callable[[str, str, str], list]:
    """Coverage for a Maven service: all its tests run with the JaCoCo agent, given through JAVA_TOOL_OPTIONS, which
    every JVM reads (so a pom that sets its own argLine needs no change), and a failing test does not stop them; then
    JaCoCo reports on the compiled main classes, never the tests'."""
    def commands(worktree: str, folder: str, out_dir: str) -> list:
        agent, cli = jacoco_jars()
        exec_file = f"{out_dir}/jacoco.exec"

        def report() -> list[str]:  # after the tests, which compiled the classes
            classes = sorted(str(p) for p in Path(in_folder(worktree, folder)).rglob("target/classes") if p.is_dir())
            return ["java", "-jar", cli, "report", exec_file, *(a for c in classes for a in ("--classfiles", c)),
                    "--xml", f"{out_dir}/jacoco.xml"]

        return [["env", f"JAVA_TOOL_OPTIONS=-javaagent:{agent}=destfile={exec_file},append=true",
                 *build(worktree, folder), "test", "-Dmaven.test.failure.ignore=true", "-DtestFailureIgnore=true"],
                report]
    return commands


@dataclass(frozen=True)
class Kind:
    name: str
    description: str
    log_format: LogFormat
    notes: str = ""  # what every AI run is told about this kind of code (Markdown)
    history_notes: str = ""  # what to know when tracing which commit introduced a problem
    toolchain: Toolchain | None = None  # None: Fix this is not set up for this kind yet
    # The API endpoints a finding is about, from the checkout (source) and the finding, each with its verb, full path,
    # operation id and the link to its documentation (the last argument: the documentation site's address, or "")
    endpoints: Callable[[str | None, dict, str], list[dict]] | None = None


def notes(path: Path) -> str:
    """A notes file's text, without its trailing newline."""
    return path.read_text().strip()


def _all() -> dict[str, Kind]:
    from ..packs import obp
    from . import go, python, rust_tracing, scala_http4s, spring_boot, sveltekit, vue_express

    return {k.name: k for k in (*obp.kinds(), sveltekit.KIND, vue_express.KIND, scala_http4s.KIND, spring_boot.KIND,
                                  rust_tracing.KIND, python.KIND, go.KIND)}


KINDS = _all()


def kind_of(name: str) -> Kind:
    try:
        return KINDS[name]
    except KeyError:
        raise ValueError(f"Senti does not know the kind {name!r} ({', '.join(KINDS)})") from None
