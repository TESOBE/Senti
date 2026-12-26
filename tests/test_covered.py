import json
import shutil
import subprocess
import sys
from dataclasses import replace

import pytest

from senti import covered, resilience
from senti.kinds import CoverageUnavailable, Toolchain, kind_of
from senti.store import Store, now


def test_each_report_format_is_read_without_counting_the_tests(tmp_path):
    (tmp_path / "py").mkdir()
    (tmp_path / "py" / "coverage.xml").write_text(
        '<coverage><packages><package><classes>'
        '<class filename="src/app/core.py"><lines><line number="1" hits="1"/><line number="2" hits="0"/></lines></class>'
        '<class filename="tests/test_core.py"><lines><line number="1" hits="1"/></lines></class>'
        '</classes></package></packages></coverage>')
    (tmp_path / "jvm").mkdir()
    (tmp_path / "jvm" / "jacoco.xml").write_text(
        '<report name="x"><package name="p"><counter type="LINE" missed="99" covered="99"/></package>'
        '<counter type="INSTRUCTION" missed="5" covered="5"/><counter type="LINE" missed="30" covered="10"/></report>')
    (tmp_path / "rust").mkdir()
    (tmp_path / "rust" / "lcov.info").write_text(
        "SF:/w/src/main.rs\nLF:10\nLH:4\nend_of_record\nSF:/w/tests/it.rs\nLF:5\nLH:5\nend_of_record\n")
    (tmp_path / "node").mkdir()
    (tmp_path / "node" / "coverage-summary.json").write_text(json.dumps({
        "total": {"lines": {"total": 999, "covered": 999}},
        "/w/src/lib/a.ts": {"lines": {"total": 8, "covered": 6}},
        "/w/src/lib/a.test.ts": {"lines": {"total": 3, "covered": 3}}}))
    (tmp_path / "go").mkdir()
    (tmp_path / "go" / "coverage.out").write_text(
        "mode: set\nm/a.go:1.1,2.2 3 1\nm/a.go:3.1,4.2 2 0\nm/a.go:3.1,4.2 2 1\nm/b.go:1.1,2.2 5 0\n")
    assert covered.read_cobertura(tmp_path / "py" / "coverage.xml") == (1, 2)
    assert covered.read_jacoco(tmp_path / "jvm" / "jacoco.xml") == (10, 40)  # the report's own counter, not a package's
    assert covered.read_lcov(tmp_path / "rust" / "lcov.info") == (4, 10)
    assert covered.read_istanbul_summary(tmp_path / "node" / "coverage-summary.json") == (6, 8)
    # A block run by either package's tests counts once, as covered
    assert covered.read_go_profile(tmp_path / "go" / "coverage.out") == (5, 10)
    assert covered.read(str(tmp_path))[:2] == (1 + 10 + 4 + 6 + 5, 2 + 40 + 10 + 8 + 10)
    assert covered.read(str(tmp_path / "nothing")) is None


def fake_toolchain(script: str) -> Toolchain:
    """A toolchain whose coverage command runs a Python snippet in the report's folder."""
    return Toolchain(build=lambda w, f: [], compile_goal=(), test_goal="", source_dirs=(),
                     coverage=lambda worktree, folder, out_dir: [[sys.executable, "-c", script, out_dir]])


def test_a_run_reads_what_the_tests_wrote_and_says_why_when_they_wrote_nothing(tmp_path):
    out = str(tmp_path / "out")
    wrote = fake_toolchain("import sys; open(sys.argv[1] + '/lcov.info', 'w').write('SF:src/a.rs\\nLF:4\\nLH:3\\nend_of_record\\n'); sys.exit(1)")
    # A test that failed does not stop the measure
    assert covered.measure_in(str(tmp_path), wrote, out, lambda *a: None) == (3, 4, ["lcov.info"])
    silent = fake_toolchain("print('error: no such command: `llvm-cov`')")
    with pytest.raises(CoverageUnavailable, match="no such command"):
        covered.measure_in(str(tmp_path), silent, out, lambda *a: None)
    none = Toolchain(build=lambda w, f: [], compile_goal=(), test_goal="", source_dirs=())
    with pytest.raises(CoverageUnavailable, match="cannot measure"):
        covered.measure_in(str(tmp_path), none, out, lambda *a: None)


def test_every_kind_with_fix_this_can_measure_coverage_without_changing_the_project(tmp_path):
    for name in ("python", "go", "rust-tracing", "sveltekit", "vue-express"):
        commands = kind_of(name).toolchain.at("app").coverage("/w", "app", str(tmp_path))
        assert str(tmp_path) in " ".join(commands[0])  # the report goes out of the worktree
    assert "--with" in kind_of("python").toolchain.coverage("/w", "", "/o")[0]  # pytest-cov only for this run


def test_the_jvm_kinds_say_how_to_fetch_jacoco_when_it_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("obp-api", "spring-boot", "scala-http4s"):
        with pytest.raises(CoverageUnavailable, match="mvn dependency:get"):
            kind_of(name).toolchain.coverage("/w", "", "/o")
    for jar in ("org.jacoco.agent/0.8.12/org.jacoco.agent-0.8.12-runtime.jar", "org.jacoco.cli/0.8.12/org.jacoco.cli-0.8.12-nodeps.jar"):
        path = tmp_path / ".m2/repository/org/jacoco" / jar
        path.parent.mkdir(parents=True)
        path.write_text("")
    (tmp_path / "w/obp-api/target/classes").mkdir(parents=True)
    test, report = kind_of("obp-api").toolchain.coverage(str(tmp_path / "w"), "", "/o")
    # The agent comes through the environment, so OBP-API's own argLine is left as it is; failing tests do not stop it
    assert test[1].startswith("JAVA_TOOL_OPTIONS=-javaagent:") and "-Dmaven.test.failure.ignore=true" in test
    assert "--classfiles" in report() and str(tmp_path / "w/obp-api/target/classes") in report()


@pytest.mark.skipif(not shutil.which("go"), reason="needs Go")
def test_go_coverage_is_measured_for_real(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/m\n\ngo 1.21\n")
    (tmp_path / "m.go").write_text("package m\n\nfunc Used() int { return 1 }\n\nfunc Unused() int {\n\tx := 2\n\treturn x\n}\n")
    (tmp_path / "m_test.go").write_text('package m\n\nimport "testing"\n\nfunc TestUsed(t *testing.T) { Used() }\n')
    found = covered.measure_in(str(tmp_path), kind_of("go").toolchain.at(""), str(tmp_path / "out"), lambda *a: None)
    assert found[0] == 1 and found[1] == 3


@pytest.fixture
def cfg(config, tmp_path):
    source = tmp_path / "svc"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    return replace(config, kind="python", obp_api_source=str(source), fix_worktree=str(tmp_path / "svc-sentinel-fixes"),
                   coverage_hours=24, sonarcloud_project="")


def test_senti_measures_coverage_once_per_commit_and_the_score_shows_it(cfg):
    head = subprocess.run(["git", "-C", cfg.obp_api_source, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    part = resilience.coverage_part(Store(cfg.db_path), cfg, None)
    assert part["score"] is None and "Not measured yet" in part["why"]
    assert covered.due(cfg, head)
    store = Store(cfg.db_path)
    store.db.execute("INSERT INTO coverage_runs (queued_at, done_at, git_commit, status, covered, total) "
                     "VALUES (?, ?, ?, 'done', 3, 4)", (now(), now(), head))
    store.commit()
    assert not covered.due(cfg, head)  # the same commit
    assert not covered.due(cfg, "another")  # a new commit, but measured less than SENTINEL_COVERAGE_HOURS ago
    part = resilience.coverage_part(store, cfg, None)
    store.close()
    assert part["score"] == 75 and part["items"][0] == {"name": "Test coverage", "value": "75.0 %",
                                                        "issue": part["items"][0]["issue"]}
    assert "3 of the 4 lines" in part["items"][1]["value"]
    assert not covered.due(replace(cfg, coverage_hours=0), "another")
    # SonarCloud's figure, when it has one, goes first
    assert resilience.coverage_part(None, cfg, 90.0)["score"] == 90


def test_the_score_and_its_inputs_are_kept_at_every_measure_for_the_page(cfg):
    resilience.measure(cfg)
    resilience.measure(cfg)
    history = resilience.view([cfg], cfg)["history"]
    assert len(history) == 2 and set(history[0]["parts"]) == set(resilience.WEIGHTS)
    store = Store(cfg.db_path)
    store.db.execute("UPDATE resilience_history SET ts = ? WHERE rowid = 1", (now() - 40 * 86400,))
    store.commit()
    store.close()
    assert len(resilience.view([cfg], cfg)["history"]) == 1  # the page shows 30 days at most

