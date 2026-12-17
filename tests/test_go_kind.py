"""The go kind: the standard log package's lines, as OBP-Stripe writes them."""

from senti.kinds import KINDS, kind_of
from senti.packs.obp.app_directory import APPS
from senti.signatures import parse_line, signature_of

GO = kind_of("go")


def warning(product: str, time="11:22:33") -> str:
    return f"2026/12/03 {time} WARNING: sync: OBP-API answered 503 for GET /obp/v6.0.0/banks/gh.29.uk/products/{product}"


def test_the_kind_is_known_and_can_be_fixed():
    assert "go" in KINDS and GO.toolchain is not None


def test_a_line_is_read_without_its_level_prefix_and_with_its_time():
    parsed = parse_line(warning("gold"), GO)
    assert parsed.message == "sync: OBP-API answered 503 for GET /obp/v6.0.0/banks/gh.29.uk/products/gold"
    assert (parsed.logger, parsed.thread, parsed.detail) == ("", "", "")
    assert parsed.ts.isoformat() == "2026-12-03T11:22:33"


def test_lines_that_differ_only_in_values_are_one_signature():
    a, b = parse_line(warning("prod_Q1x7Kd"), GO), parse_line(warning("prod_R9mM2a", time="12:00:00"), GO)
    assert signature_of("warning", a, GO).id == signature_of("warning", b, GO).id
    assert signature_of("warning", a, GO).endpoint.startswith("/obp/v6.0.0/banks")


def test_a_panic_names_what_went_wrong_and_keeps_its_trace():
    raw = ("2026/12/03 11:22:33 panic: runtime error: index out of range [3] with length 3\n"
           "goroutine 7 [running]:\nmain.(*Catalogue).price(...)\n\t/src/catalogue.go:88")
    parsed = parse_line(raw, GO)
    assert parsed.detail.startswith("goroutine 7 [running]:")
    assert signature_of("error", parsed, GO).exception == "runtime error"


def test_a_line_not_from_the_log_package_is_a_plain_message():
    parsed = parse_line("exit status 1", GO)
    assert (parsed.ts, parsed.message) == (None, "exit status 1")


def test_a_fix_is_compiled_and_tested_with_go_in_the_services_folder():
    toolchain = GO.toolchain.at("server")
    assert toolchain.command("/w") == ["go", "-C", "/w/server"]
    assert toolchain.compile_goal == ("test", "-count=1", "-run", "^$", "./...")
    assert toolchain.source_dirs == ("server",)
    assert "Go module in {worktree}/server." in toolchain.fix_notes and "{folder}" not in toolchain.fix_notes
    assert "Go module in {worktree}." in GO.toolchain.at("").fix_notes  # a module at the top of its checkout


def test_obp_stripe_is_an_app_found_in_the_app_directory():
    stripe = APPS["stripe"]
    assert (stripe.directory_name, stripe.monitoring_path, stripe.service, stripe.kind, stripe.folder) == (
        "public_obp_stripe_url", "/monitoring", "obp-stripe", "go", "server")


def test_a_module_at_the_top_of_its_checkout_can_have_a_probes_mistake_thrown_away(tmp_path):
    import subprocess
    from senti import fixer
    toolchain = GO.toolchain.at("")
    assert toolchain.source_dirs == (".",) and toolchain.source_paths("/w") == ["/w"]  # git refuses an empty path
    run = lambda *args: subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    (tmp_path / "main.go").write_text("package main\n")
    run("add", "-A")
    run("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "One")
    (tmp_path / "main.go").write_text("package main // a mistake\n")
    (tmp_path / "new.go").write_text("package main\n")
    fixer.discard(str(tmp_path), toolchain)
    assert (tmp_path / "main.go").read_text() == "package main\n" and not (tmp_path / "new.go").exists()
