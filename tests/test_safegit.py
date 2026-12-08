"""The git Claude runs see (safegit.py): it refuses the options that run another program or write a file."""

import os
import subprocess
from pathlib import Path

import pytest

from senti import analyst, safegit

SOURCE = "/srv/src"


@pytest.mark.parametrize("args", [
    ["grep", "-O", "touch /tmp/x", "hello"],
    ["grep", "-Otouch /tmp/x", "hello"],
    ["grep", "-nO'touch /tmp/x'", "hello"],
    ["grep", "--open-files-in-pager=touch /tmp/x", "hello"],
    ["grep", "--open=touch /tmp/x", "hello"],
    ["log", "--output=/tmp/x", "-1"],
    ["log", "--out=/tmp/x"],
    ["show", "--output", "/tmp/x", "HEAD"],
    ["diff", "--ext-diff", "HEAD~1"],
    ["show", "--textconv", "HEAD:a"],
    ["diff", "--no-index", "/etc/passwd", "a"],
])
def test_the_options_that_run_a_program_write_a_file_or_read_elsewhere_are_refused(args):
    assert safegit.refusal(["-C", SOURCE, *args])


@pytest.mark.parametrize("args", [
    ["grep", "-n", "X-OBP", "HEAD", "--", "obp-api/"],
    ["grep", "-nE", "TODO|FIXME", "HEAD"],
    ["grep", "-e", "Ordinary", "HEAD"],
    ["grep", "-m5", "foo", "--", "-O"],  # after --, paths only
    ["grep", "-e", "-O", "HEAD"],  # after -e, the pattern
    ["grep", "--text", "-n", "foo"],
    ["log", "--oneline", "-5", "--", "a.scala"],
    ["log", "-p", "--since=2 weeks", "--no-ext-diff", "--no-textconv"],
    ["show", "HEAD:obp-api/pom.xml"],
    ["diff", "-O", "orderfile", "HEAD~1"],  # in diff, -O only reads an order file
    ["diff", "--output-indicator-new=+", "HEAD~1"],
    ["blame", "-L", "10,20", "a.scala"],
    ["rev-parse", "HEAD"],
    ["status", "--short"],
])
def test_reading_the_code_is_allowed(args):
    assert safegit.refusal(["-C", SOURCE, *args]) is None


def test_another_subcommand_is_left_to_the_runs_permission_rules():
    assert safegit.refusal(["worktree", "list"]) is None
    assert safegit.refusal(["--exec-path=/tmp/evil", "log"])


def test_the_wrapper_refuses_before_git_runs_and_runs_git_otherwise(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "first"], check=True)
    env = {**os.environ, **analyst.run_env()}
    ran = tmp_path / "ran"
    refused = subprocess.run(["git", "-C", str(repo), "grep", f"-Otouch {ran}", "hello"], env=env, capture_output=True, text=True)
    assert refused.returncode != 0 and "Senti refused" in refused.stderr and not ran.exists()
    wrote = tmp_path / "wrote"
    refused = subprocess.run(["git", "-C", str(repo), "log", f"--output={wrote}"], env=env, capture_output=True, text=True)
    assert refused.returncode != 0 and not wrote.exists()
    allowed = subprocess.run(["git", "-C", str(repo), "log", "--format=%s"], env=env, capture_output=True, text=True)
    assert allowed.returncode == 0 and allowed.stdout.strip() == "first"


def test_runs_read_only_their_own_folders():
    rules = analyst.read_rules(SOURCE)
    assert rules == [f"Read(/{SOURCE}/**)", f"Grep(/{SOURCE}/**)", f"Glob(/{SOURCE}/**)"]
    assert Path(analyst.SHIMS / "git").exists()
