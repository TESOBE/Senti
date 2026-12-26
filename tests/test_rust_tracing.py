"""The rust-tracing kind: the tracing crate's JSON lines, read by their fields."""

import shutil
import subprocess

import pytest

from senti.kinds import KINDS, kind_of, rust_tracing
from senti.signatures import parse_line, signature_of

RUST = kind_of("rust-tracing")


def warn(currency: str, ts="2026-11-06T16:31:27.357523Z") -> str:
    return ('{"timestamp":"' + ts + '","level":"WARN","fields":{"message":"USD/fiat leg fell back","currency":"'
            + currency + '","used":"er-api","failed":"pyth: HTTP status client error (401 Unauthorized)"},'
            '"target":"my_service::fx"}')


def test_the_kind_is_known():
    assert "rust-tracing" in KINDS and RUST.toolchain is not None


def test_a_line_is_read_by_its_fields():
    parsed = parse_line(warn("KES"), RUST)
    assert (parsed.logger, parsed.thread, parsed.message) == ("my_service::fx", "", "USD/fiat leg fell back")
    assert parsed.ts.isoformat() == "2026-11-06T16:31:27.357523+00:00"
    assert parsed.detail.splitlines() == ["currency=KES", "used=er-api",
                                          "failed=pyth: HTTP status client error (401 Unauthorized)"]


def test_the_error_field_comes_first_in_the_detail():
    raw = ('{"timestamp":"2026-11-06T16:49:10.154360Z","level":"WARN","fields":{"message":"registry refresh failed",'
           '"attempt":3,"error":"upstream returned 401 Unauthorized"},"target":"my_service::routing"}')
    assert parse_line(raw, RUST).detail.splitlines() == ["error=upstream returned 401 Unauthorized", "attempt=3"]


def test_lines_that_differ_only_in_values_are_one_signature():
    a, b = parse_line(warn("KES"), RUST), parse_line(warn("TZS", ts="2026-11-06T17:00:00.000000Z"), RUST)
    assert signature_of("warning", a, RUST).id == signature_of("warning", b, RUST).id
    sig = signature_of("warning", a, RUST)
    assert (sig.template, sig.exception, sig.endpoint) == ("USD/fiat leg fell back", "", "")


@pytest.mark.parametrize("raw", ['{"not": "a log line"}', '{"level":"INFO","fields":{"x":1}}', '{broken', '[1, 2]',
                                 "thread 'main' panicked at src/main.rs:12:5"])
def test_what_is_not_a_tracing_line_is_a_plain_message(raw):
    parsed = parse_line(raw, RUST)
    assert parsed.ts is None and parsed.message == raw


def test_fix_this_builds_the_crate_in_its_folder_with_cargo():
    toolchain = RUST.toolchain.at("seq")
    assert toolchain.command("/w") == [str(rust_tracing.CARGO_IN), "/w/seq"]
    assert toolchain.source_dirs == ("seq/src", "seq/tests", "seq/crates")  # crates/: a Cargo workspace's members
    assert "Rust crate in {worktree}/seq" in toolchain.fix_notes
    assert RUST.toolchain.at("").source_dirs == ("src", "tests", "crates")  # a crate or workspace at the top of its checkout


@pytest.mark.skipif(not shutil.which("cargo"), reason="cargo is not installed")
def test_the_compile_goal_checks_a_crate_and_its_tests(tmp_path):
    crate = tmp_path / "seq"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text('[package]\nname = "seq"\nversion = "0.1.0"\nedition = "2021"\n')
    (crate / "src" / "lib.rs").write_text("pub fn step(n: u8) -> u8 { n % 16 }\n\n#[cfg(test)]\nmod tests {\n"
                                         "    #[test]\n    fn wraps() { assert_eq!(super::step(17), 1); }\n}\n")
    toolchain = RUST.toolchain.at("seq")
    command = [*toolchain.command(str(tmp_path)), *toolchain.compile_goal]
    assert subprocess.run(command, capture_output=True, text=True, timeout=300).returncode == 0
    # A mistake in the test code is caught too: the tests are checked, not only the library
    (crate / "src" / "lib.rs").write_text("pub fn step(n: u8) -> u8 { n % 16 }\n\n#[cfg(test)]\nmod tests {\n"
                                         "    #[test]\n    fn wraps() { assert_eq!(super::step(\"17\"), 1); }\n}\n")
    assert subprocess.run(command, capture_output=True, text=True, timeout=300).returncode != 0
