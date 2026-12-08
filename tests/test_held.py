"""An AI run is held to its own instance, or its own service's code, so that what it finds lands where it belongs (held.py)."""

import json
import logging
import threading

import pytest

from senti import cli, held
from senti.config import Config
from senti.store import Store

SETUP = """
[[service]]
name = "node"
kind = "rust-tracing"
source = "/nowhere/node"
sources = ["monitoring"]

[[service]]
name = "cohort"
kind = "rust-tracing"
source = "/nowhere/cohort"
sources = ["monitoring"]

[[environment]]
name = "local"

[[instance]]
id = "node-a"
service = "node"
environment = "local"
url = "http://127.0.0.1:18088"

[[instance]]
id = "node-b"
service = "node"
environment = "local"
url = "http://127.0.0.1:18089"

[[instance]]
id = "cohort-local"
service = "cohort"
environment = "local"
url = "http://127.0.0.1:18090"
"""

FINDING = {"key": "warns-once-per-entity", "title": "t", "category": "readability", "signature_ids": [], "evidence": "e",
           "hypothesis": "h", "files": ["src/a.rs:3"], "suggested_fix": "f", "impact": 2, "confidence": 0.8, "effort": 1,
           "trend": "new"}


@pytest.fixture(autouse=True)
def leave_logging_as_it_was():
    """cli.main sets up logging and names this thread's instance in its lines: undo both for the tests after these."""
    thread, root = threading.current_thread(), logging.getLogger()
    tag, handlers, level = getattr(thread, "obp_base_url", None), list(root.handlers), root.level
    yield
    thread.obp_base_url = tag
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def setup(senti_home, monkeypatch):
    (senti_home / "senti.toml").write_text(SETUP)
    monkeypatch.chdir(senti_home)
    for name in (held.ONLY_INSTANCE, held.ONLY_SERVICE, "SENTINEL_INSTANCE"):
        monkeypatch.delenv(name, raising=False)
    return {c.name: c for c in Config.all_from_env()}


def held_to(monkeypatch, env: dict) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)


def write(folder, name: str, content) -> str:
    path = folder / name
    path.write_text(json.dumps(content))
    return str(path)


def keys_in(config: Config) -> dict[str, str | None]:
    store = Store(config.db_path)
    try:
        return {f["key"]: f["origin"] for f in store.findings()}
    finally:
        store.close()


def test_the_analyst_imports_its_own_labelled_file_into_its_own_instance(setup, monkeypatch):
    held_to(monkeypatch, held.instance_env(setup["cohort-local"]))
    path = write(held.instance_folder("cohort-local"), "findings-1.json",
                 {"instance": "cohort-local", "service": "cohort", "findings": [FINDING]})
    cli.main(["findings", "import", path])
    assert keys_in(setup["cohort-local"]) == {"warns-once-per-entity": None}
    assert keys_in(setup["node-a"]) == {}


def test_a_file_naming_another_instance_is_refused(setup, monkeypatch):
    # The bug this guards against: one instance's analysis importing another's findings file
    held_to(monkeypatch, held.instance_env(setup["node-a"]))
    path = write(held.instance_folder("node-a"), "findings-1.json",
                 {"instance": "cohort-local", "service": "cohort", "findings": [FINDING]})
    with pytest.raises(SystemExit, match="only be imported into the instance it names"):
        cli.main(["findings", "import", path])
    assert keys_in(setup["node-a"]) == {}


def test_a_file_from_another_runs_folder_is_refused(setup, monkeypatch):
    held_to(monkeypatch, held.instance_env(setup["node-a"]))
    path = write(held.instance_folder("cohort-local"), "findings-1.json",
                 {"instance": "node-a", "service": "node", "findings": [FINDING]})
    with pytest.raises(SystemExit, match="this run's own folder"):
        cli.main(["findings", "import", path])


def test_an_unlabelled_list_is_refused(setup, monkeypatch):
    held_to(monkeypatch, held.instance_env(setup["node-a"]))
    path = write(held.instance_folder("node-a"), "findings-1.json", [FINDING])
    with pytest.raises(SystemExit, match="naming where the findings belong"):
        cli.main(["findings", "import", path])


def test_a_held_run_may_not_name_another_instance_or_start_senti(setup, monkeypatch, capsys):
    held_to(monkeypatch, held.instance_env(setup["node-a"]))
    with pytest.raises(SystemExit, match="held to the instance node-a"):
        cli.main(["--instance", "cohort-local", "findings", "list"])
    with pytest.raises(SystemExit, match="held to the instance node-a"):
        cli.main(["findings", "list", "--service", "node"])
    with pytest.raises(SystemExit, match="may not use senti run"):
        cli.main(["run"])
    cli.main(["--instance", "node-a", "findings", "list"])  # its own is fine


def test_code_findings_go_to_the_services_first_instance_whatever_the_run_asks(setup, monkeypatch):
    held_to(monkeypatch, held.service_env("node"))
    folder = held.code_folder("node")
    path = write(folder, "source-findings-1.json", {"service": "node", "origin": "code", "findings": [FINDING]})
    cli.main(["findings", "import", "--service", "node", path])
    assert keys_in(setup["node-a"]) == {"warns-once-per-entity": "code"}  # node-a is first in senti.toml
    assert keys_in(setup["node-b"]) == {}
    # Held to node's code: not cohort's, and not into an instance directly
    other = write(folder, "source-findings-2.json", {"service": "cohort", "origin": "code", "findings": [FINDING]})
    with pytest.raises(SystemExit, match="held to the code of node"):
        cli.main(["findings", "import", "--service", "cohort", other])
    as_instance = write(folder, "source-findings-3.json", {"instance": "node-b", "service": "node", "findings": [FINDING]})
    with pytest.raises(SystemExit, match="import with --service node"):
        cli.main(["--instance", "node-b", "findings", "import", as_instance])
    with pytest.raises(SystemExit, match="held to the code of node"):
        cli.main(["--instance", "cohort-local", "findings", "list"])


def test_findings_import_refuses_a_second_file(setup, monkeypatch, capsys):
    held_to(monkeypatch, held.service_env("node"))
    with pytest.raises(SystemExit) as e:
        cli.main(["findings", "import", "a.json", "--service", "node", "b.json"])
    assert e.value.code == 2
    assert "unrecognized arguments: b.json" in capsys.readouterr().err


def test_a_code_finding_keeps_its_origin_when_raised_again(setup):
    store = Store(setup["node-a"].db_path)
    try:
        store.upsert_finding(FINDING, held.CODE)
        store.upsert_finding({**FINDING, "title": "again"})
        assert store.db.execute("SELECT origin, title FROM findings").fetchone()[:] == ("code", "again")
    finally:
        store.close()


def test_every_instance_of_the_service_sees_its_code_findings(setup):
    from senti.web import code_findings
    store = Store(setup["node-a"].db_path)
    try:
        store.upsert_finding(FINDING, held.CODE)
        store.upsert_finding({**FINDING, "key": "only-on-node-a"})  # not about the code: stays node-a's own
        store.commit()
    finally:
        store.close()
    configs = list(setup.values())
    home = code_findings(configs, setup["node-a"])
    elsewhere = code_findings(configs, setup["node-b"])
    assert (home["home"], home["here"], elsewhere["here"]) == ("node-a", True, False)
    assert [f["key"] for f in elsewhere["findings"]] == ["warns-once-per-entity"]
    assert [i["name"] for i in elsewhere["instances"]] == ["node-a", "node-b"]
    assert code_findings(configs, setup["cohort-local"])["findings"] == []


@pytest.mark.parametrize("argv", [["ignore", "abc"], ["feedback", "1", "dismissed"], ["config", "import-env", "--write"]])
def test_a_held_run_may_not_hide_signatures_respond_to_findings_or_write_the_setup(setup, monkeypatch, argv):
    held_to(monkeypatch, held.instance_env(setup["cohort-local"]))
    with pytest.raises(SystemExit) as refused:
        cli.main(argv)
    assert "only a person may" in str(refused.value)
