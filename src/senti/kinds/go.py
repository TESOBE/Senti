"""A Go service that logs with the standard log package, such as OBP-Stripe.

Its lines are the log package's default layout, the date and time and then the message, which starts with its level:

    2026/12/03 11:22:33 WARNING: sync: OBP-API answered 503 for GET /obp/v6.0.0/banks/gh.29.uk/products

The level prefix (INFO:, WARNING:, ERROR:) is taken off the message, as the log cache already says the level. The log package has no logger or thread, so a line's place in the code is found from its message. A panic's message (`panic: runtime error: ...`) names what went wrong, and its goroutine trace follows on the next lines. Fix this checks a fix by compiling the code and its tests with go, and running the tests named.
"""

import re

from . import NOTES, Kind, LogFormat, Toolchain, in_folder, notes

NEVER = re.compile(r"(?!)")  # matches nothing: a line `structured` does not read is a plain message
LINE = re.compile(r"^(?P<date>\d{4}/\d\d/\d\d) (?P<time>\d\d:\d\d:\d\d(?:\.\d+)?) "
                  r"(?:(?:INFO|WARNING|WARN|ERROR|FATAL|DEBUG|TRACE): )?(?P<body>.*)", re.DOTALL)
# What went wrong in a panic, `panic: runtime error: index out of range`, or an error type named in the message
EXCEPTIONS = (re.compile(r"^panic: ([^\n:]+)", re.MULTILINE),
              re.compile(r"\b((?:[a-z]\w*\.)?\*?[A-Z]\w*Error)\b"))
PATH = re.compile(r"/obp/v\d+\.\d+\.\d+[\w./{}-]*")


def structured(raw: str) -> dict | None:
    """The parts of one log package line, with its date and time as ISO 8601 (the machine's local time), or None if the line does not start with them."""
    match = LINE.match(raw)
    if not match:
        return None
    message, _, detail = match["body"].partition("\n")
    return {"ts": f"{match['date'].replace('/', '-')} {match['time']}", "logger": "", "message": message, "detail": detail}


LOG_FORMAT = LogFormat(line=NEVER, exceptions=EXCEPTIONS, path=PATH, path_kept=3, structured=structured)

FIX_NOTES = (
    "- Read {worktree}/CLAUDE.md first if it is there: it says how the code is written.\n"
    "- The code is a Go module in {worktree}/{folder}. A test is a `func TestXxx(t *testing.T)` in a `_test.go` file "
    "next to the code it checks, named by what it shows.\n"
    "- Keep to the standard library and the modules go.mod already requires: add none. Leave go.mod and go.sum as they are.\n"
    "- Format what you change as gofmt does."
)


def go(worktree: str, folder: str) -> list[str]:
    """go, run in the service's folder of the worktree (its go.mod)."""
    return ["go", "-C", in_folder(worktree, folder)]


TOOLCHAIN = Toolchain(
    build=go,
    # Compiles the code and its tests and runs no test: -run matches no test name
    compile_goal=("test", "-count=1", "-run", "^$", "./..."),
    test_goal="test -count=1 -run '^(TestOne|TestTwo)$' ./...",
    source_dirs=("{folder}",),
    fix_notes=FIX_NOTES,
    coverage=lambda worktree, folder, out_dir: [[*go(worktree, folder), "test", "-count=1", f"-coverprofile={out_dir}/coverage.out", "./..."]],
)

KIND = Kind("go", __doc__.split("\n")[0], LOG_FORMAT, notes(NOTES / "go.md"), toolchain=TOOLCHAIN)
