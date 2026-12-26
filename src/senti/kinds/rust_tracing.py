"""A Rust service that logs with the tracing crate's JSON format (`tracing_subscriber::fmt().json()`).

One JSON object per line:

    {"timestamp":"2026-11-06T16:31:27.357523Z","level":"WARN","fields":{"message":"USD/fiat leg fell back",
     "currency":"KES","error":"HTTP status client error (401 Unauthorized)"},"target":"my_service::fx"}

The message is the template and the other fields are the values, so nothing has to be cut out of the text to tell two
lines of one problem apart. The fields go to the line's detail, `error` first, as `name=value` lines. The target (the
module) is the logger; there is no thread. A line that is not such an object (a panic, a library's output) is a plain
message.

Fix this builds with cargo, run in the service's folder of the worktree (its Cargo.toml) by Senti's script shims/cargo-in, because cargo's own -C is only on the nightly channel and Claude Code refuses `env -C <folder> cargo` whatever its rules say. Only the crate's default features are built, so code behind a feature that is not on by default is not compiled where Senti runs; the system libraries the default features need (such as libudev or ALSA for hardware crates) must be installed there.
"""

import json
import re
from datetime import datetime
from pathlib import Path

from . import NOTES, Kind, LogFormat, Toolchain, in_folder, notes

NEVER = re.compile(r"(?!)")  # matches nothing: what is not a JSON line is a plain message


def structured(raw: str) -> dict | None:
    """The parts of one tracing JSON line, or None if the line is not one."""
    if not raw.startswith("{"):
        return None
    try:
        entry = json.loads(raw)
    except ValueError:
        return None
    fields = entry.get("fields") if isinstance(entry, dict) else None
    if not isinstance(fields, dict) or not isinstance(fields.get("message"), str) or "level" not in entry:
        return None
    values = {k: v for k, v in fields.items() if k != "message"}
    detail = "\n".join(f"{k}={values[k]}" for k in sorted(values, key=lambda k: k != "error"))
    return {"ts": str(entry.get("timestamp", "")), "logger": str(entry.get("target", "")),
            "message": fields["message"], "detail": detail}


LOG_FORMAT = LogFormat(line=NEVER, exceptions=(), path=NEVER, path_kept=0, structured=structured)

FIX_NOTES = (
    "- Read {worktree}/CLAUDE.md first if it is there: it says how the code is written.\n"
    "- The code is a Rust crate in {worktree}/{folder}. A unit test goes in the `#[cfg(test)] mod tests` of the file it checks "
    "(add one if the file has none); a test of the public interface goes in tests/. Name a test by what it shows.\n"
    "- Keep to the crates Cargo.toml already has: add none, and leave Cargo.toml and Cargo.lock as they are.\n"
    "- No new `unwrap()` or `expect()` on anything that can fail at run time: handle it, or pass it up with `?`. No `unsafe`.\n"
    "- Only the default features are compiled here: code behind a feature that is not on by default (`#[cfg(feature = ...)]`) "
    "is not, so change it only with care, and say in your answer that it was not compiled.\n"
    "- Format what you change as rustfmt does."
)


CARGO_IN = Path(__file__).resolve().parent.parent / "shims" / "cargo-in"  # runs cargo in the folder named first


def cargo(worktree: str, folder: str) -> list[str]:
    """cargo, run in the service's folder of the worktree (its Cargo.toml), by its full path so Senti's own runs and
    Claude's reach the same script."""
    return [str(CARGO_IN), in_folder(worktree, folder)]


TOOLCHAIN = Toolchain(
    build=cargo,
    # Checks the code and every target, its tests included, and runs nothing
    compile_goal=("check", "--all-targets", "--quiet"),
    test_goal="test -- test_one test_two",
    # A Cargo workspace keeps its member crates, each with its own src/ and tests/, in crates/ by convention
    source_dirs=("{folder}/src", "{folder}/tests", "{folder}/crates"),
    fix_notes=FIX_NOTES,
    # cargo-llvm-cov (cargo install cargo-llvm-cov): without it, cargo says there is no such command, and that is shown
    coverage=lambda worktree, folder, out_dir: [[*cargo(worktree, folder), "llvm-cov", "--lcov", "--output-path",
                                                 f"{out_dir}/lcov.info"]],
)

KIND = Kind("rust-tracing", __doc__.split("\n")[0], LOG_FORMAT, notes(NOTES / "rust-tracing.md"), toolchain=TOOLCHAIN)
