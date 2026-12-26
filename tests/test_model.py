import tomllib

import pytest

from senti.config import Config, ConfigError, setup_from_env
from senti.model import SetupError, load, parse, to_toml
from senti.home import in_home

SETUP = """
[system]
name = "obp"

[[service]]
name = "obp-api"
kind = "obp-api"
repository = "https://github.com/OpenBankProject/OBP-API"
source = "/src/OBP-API"
sonarcloud = "OpenBankProject_OBP-API"

[[service]]
name = "portal"
kind = "sveltekit"
repository = "https://github.com/OpenBankProject/OBP-Frontend"
source = "/src/OBP-Frontend"

[[environment]]
name = "local"

[[environment]]
name = "production"

[[instance]]
service = "obp-api"
environment = "production"
url = "https://api.example.com/"
credentials = "PRODUCTION_OIDC"

[[instance]]
id = "local"
service = "obp-api"
environment = "local"
url = "http://localhost:8080"
credentials = "LOCAL_OIDC"
discover = false
"""


def test_a_setup_is_read_with_ids_from_service_and_environment():
    setup = parse(tomllib.loads(SETUP))
    production, local = setup.instances
    assert (production.id, production.url, production.discover) == ("obp-api-production", "https://api.example.com", True)
    assert (local.id, local.discover) == ("local", False)
    assert setup.service("obp-api").github_repo == "OpenBankProject/OBP-API"
    assert [e.name for e in setup.environments] == ["local", "production"]


def test_written_setup_reads_back_the_same():
    setup = parse(tomllib.loads(SETUP))
    assert parse(tomllib.loads(to_toml(setup))) == setup


@pytest.mark.parametrize("change, error", [
    (lambda t: t.replace('kind = "sveltekit"', 'kind = "cobol"'), "kind 'cobol' is not one Senti knows"),
    (lambda t: t.replace('environment = "production"', 'environment = "prod"'), "no environment 'prod'"),
    (lambda t: t.replace('credentials = "LOCAL_OIDC"', 'credentials = "local"'), "must be the prefix"),
    (lambda t: t.replace('id = "local"', 'id = "obp-api-production"'), "same name: obp-api-production"),
    (lambda t: t.replace('service = "obp-api"\nenvironment = "local"', 'service = "portal"\nenvironment = "local"'),
     "a sveltekit service is read from Prometheus, Loki or its /monitoring endpoints"),
    (lambda t: t + "\n[grafana]\nurl = 'x'\n", "Unknown section grafana"),
])
def test_mistakes_in_the_setup_are_explained(change, error):
    with pytest.raises(SetupError, match=error):
        parse(tomllib.loads(change(SETUP)))


def test_no_file_means_no_setup(tmp_path):
    assert load(tmp_path / "senti.toml") is None


def test_instances_come_from_senti_toml_when_it_is_there(config, monkeypatch, tmp_path, app_directories):
    (tmp_path / "senti.toml").write_text(SETUP)
    monkeypatch.setenv("SENTINEL_INSTANCES", "ignored")
    monkeypatch.setenv("PRODUCTION_OIDC_CLIENT_ID", "client")
    monkeypatch.setenv("PRODUCTION_OIDC_ISSUER", "https://idp.example.com/")
    app_directories["https://api.example.com"] = {"public_obp_portal_url": "https://portal.example.com"}
    app_directories["http://localhost:8080"] = {"public_obp_portal_url": "http://localhost:5174"}
    production, portal, local = Config.all_from_env()  # local discovers nothing: discover = false
    assert (production.name, production.service, production.kind, production.environment) == (
        "obp-api-production", "obp-api", "obp-api", "production")
    assert (production.oidc_client_id, production.oidc_issuer, production.oidc_client_setting) == (
        "client", "https://idp.example.com", "PRODUCTION_OIDC_CLIENT_ID")
    assert (production.obp_api_source, production.sonarcloud_project) == ("/src/OBP-API", "OpenBankProject_OBP-API")
    assert production.fix_worktree == "/src/OBP-API-sentinel-fixes"
    assert (portal.name, portal.service, portal.kind, portal.environment) == (
        "obp-api-production-portal", "portal", "sveltekit", "production")
    assert (portal.obp_base_url, portal.obp_api_source, portal.obp_api_url) == (
        "https://portal.example.com", "/src/OBP-Frontend", "https://api.example.com")
    assert (local.name, local.environment, local.db_path) == ("local", "local", in_home("sentinel-local.db"))


def test_without_senti_toml_each_instance_is_its_own_environment(config, monkeypatch, app_directories):
    monkeypatch.setenv("SENTINEL_INSTANCES", "local")
    monkeypatch.setenv("LOCAL_OBP_BASE_URL", "http://localhost:8080")
    app_directories["http://localhost:8080"] = {"public_obp_api_explorer_url": "http://localhost:5173"}
    local, explorer = Config.all_from_env()
    assert (local.service, local.kind, local.environment) == ("obp-api", "obp-api", "local")
    assert (explorer.service, explorer.kind, explorer.environment) == ("api-explorer", "vue-express", "local")


def test_import_env_keeps_each_instance_name_as_its_id(config, monkeypatch):
    monkeypatch.setenv("SENTINEL_INSTANCES", "local,ogcr")
    monkeypatch.setenv("OBP_API_SOURCE", "/src/OBP-API")
    monkeypatch.setenv("FRONTEND_SOURCE", "/src/OBP-Frontend")
    monkeypatch.setenv("SONARCLOUD_PROJECT", "OpenBankProject_OBP-API")
    for prefix in ("LOCAL", "OGCR"):
        monkeypatch.setenv(f"{prefix}_OBP_BASE_URL", f"https://{prefix.lower()}.example.com")
        monkeypatch.setenv(f"{prefix}_OIDC_CLIENT_ID", "id")
        monkeypatch.setenv(f"{prefix}_OIDC_CLIENT_SECRET", "secret")
    monkeypatch.setenv("LOCAL_OIDC_ISSUER", "http://localhost:9000/obp-oidc")
    setup, missing = setup_from_env()
    assert missing == ["OGCR_OIDC_ISSUER"]
    assert [(i.id, i.environment, i.url, i.credentials) for i in setup.instances] == [
        ("local", "local", "https://local.example.com", "LOCAL_OIDC"),
        ("ogcr", "ogcr", "https://ogcr.example.com", "OGCR_OIDC")]
    obp_api = setup.service("obp-api")
    assert (obp_api.kind, obp_api.source, obp_api.repository, obp_api.sonarcloud) == (
        "obp-api", "/src/OBP-API", "https://github.com/OpenBankProject/OBP-API", "OpenBankProject_OBP-API")
    assert [s.name for s in setup.services] == ["obp-api", "api-manager", "portal", "cohort", "sandbox-populator",
                                                 "conformator"]
    assert parse(tomllib.loads(to_toml(setup))).instances == setup.instances


def test_import_env_refuses_when_senti_toml_exists(config, tmp_path):
    (tmp_path / "senti.toml").write_text(SETUP)
    with pytest.raises(ConfigError, match="exists already"):
        setup_from_env()


def test_a_service_read_only_from_its_code_needs_no_url():
    setup = parse({"service": [{"name": "seq", "kind": "rust-tracing", "source": "/code/seq", "sources": ["code"]}],
                         "environment": [{"name": "local"}], "instance": [{"id": "seq-local", "service": "seq", "environment": "local"}]})
    assert setup.instances[0].url == ""
    with pytest.raises(SetupError, match="url is missing"):  # a service read over the network still needs one
        parse({"service": [{"name": "seq", "kind": "rust-tracing", "sources": ["code", "monitoring"]}],
                     "environment": [{"name": "local"}], "instance": [{"id": "seq-local", "service": "seq", "environment": "local"}]})



def test_a_service_can_say_where_its_code_is_in_its_checkout():
    setup = parse({"service": [{"name": "seq", "kind": "rust-tracing", "source": "/code/repo", "folder": "/SeqRust/",
                                "sources": ["code"]}],
                   "environment": [{"name": "local"}], "instance": [{"id": "seq-local", "service": "seq", "environment": "local"}]})
    assert setup.services[0].folder == "SeqRust"
    assert 'folder = "SeqRust"' in to_toml(setup)
    for outside in ("../other", "a/../../b"):
        with pytest.raises(SetupError, match="folder must be a folder inside its source"):
            parse({"service": [{"name": "seq", "kind": "rust-tracing", "folder": outside, "sources": ["code"]}]})


def test_the_folder_reaches_the_instance_and_what_claude_is_told(config, tmp_path):
    (tmp_path / "senti.toml").write_text(
        '[[service]]\nname = "seq"\nkind = "rust-tracing"\nsource = "/code/repo"\nfolder = "SeqRust"\nsources = ["code"]\n'
        'notes = "A sequencer."\n\n[[environment]]\nname = "local"\n\n'
        '[[instance]]\nid = "seq-local"\nservice = "seq"\nenvironment = "local"\n')
    (seq,) = Config.all_from_env()
    assert (seq.obp_api_source, seq.folder, seq.fix_worktree) == ("/code/repo", "SeqRust", "/code/repo-sentinel-fixes")
    assert seq.service_notes == "A sequencer. Its code is in `SeqRust/` of its checkout."


def test_a_service_named_by_an_app_directory_entry_is_found_and_read_like_an_obp_app(config, monkeypatch, tmp_path, app_directories):
    (tmp_path / "senti.toml").write_text(SETUP + '''
[[service]]
name = "ogcr-app"
kind = "sveltekit"
repository = "https://github.com/example/OGCR-App"
source = "/src/OGCR-App"
app_directory = "public_ogcr_app_url"
''')
    monkeypatch.setenv("PRODUCTION_OIDC_CLIENT_ID", "client")
    app_directories["https://api.example.com"] = {"public_ogcr_app_url": "https://ogcr-app.example.com/"}
    production, app, local = Config.all_from_env()
    assert (app.name, app.service, app.kind, app.sources) == ("obp-api-production-ogcr-app", "ogcr-app", "sveltekit", ("obp-app",))
    assert (app.obp_base_url, app.monitoring_path, app.obp_api_source, app.obp_api_url) == (
        "https://ogcr-app.example.com", "/monitoring", "/src/OGCR-App", "https://api.example.com")
    assert to_toml(load(tmp_path / "senti.toml")).count('app_directory = "public_ogcr_app_url"') == 1


def test_an_app_reads_the_sonarcloud_project_its_service_names(config, monkeypatch, tmp_path, app_directories):
    (tmp_path / "senti.toml").write_text(SETUP.replace('source = "/src/OBP-Frontend"', 'source = "/src/OBP-Frontend"\nsonarcloud = "OpenBankProject_OBP-Frontend"'))
    monkeypatch.setenv("PRODUCTION_OIDC_CLIENT_ID", "client")
    app_directories["https://api.example.com"] = {"public_obp_portal_url": "https://portal.example.com"}
    production, portal, local = Config.all_from_env()
    assert (portal.sonarcloud_project, portal.folder) == ("OpenBankProject_OBP-Frontend", "apps/portal")
    assert production.sonarcloud_project == "OpenBankProject_OBP-API"


@pytest.mark.parametrize("lines, error", [
    ('app_directory = "ogcr_app"', "app_directory must be an app directory entry"),
    ('monitoring_path = "/monitoring"', "monitoring_path needs app_directory"),
])
def test_an_app_directory_entry_is_checked(lines, error):
    with pytest.raises(SetupError, match=error):
        parse(tomllib.loads(SETUP + f'\n[[service]]\nname = "x"\nkind = "sveltekit"\n{lines}\n'))


def test_always_allow_adds_to_may_change_and_leaves_the_rest_of_the_file_as_it_was(tmp_path):
    from senti.model import add_may_change
    path = tmp_path / "senti.toml"
    path.write_text(SETUP.replace('source = "/src/OBP-Frontend"', 'source = "/src/OBP-Frontend"  # the monorepo'))
    assert add_may_change(path, "obp-api", "release_notes.md") == ("release_notes.md",)
    assert add_may_change(path, "obp-api", "scripts/") == ("release_notes.md", "scripts")
    assert add_may_change(path, "obp-api", "scripts") == ("release_notes.md", "scripts")  # already there: unchanged
    text = path.read_text()
    assert text.count("may_change =") == 1
    assert '# the monorepo' in text and text.replace(
        '# What Fix this may change besides its kind\'s folders (Always allow, beside a by-hand fix, adds to it)\n'
        'may_change = ["release_notes.md", "scripts"]\n', '') == SETUP.replace(
        'source = "/src/OBP-Frontend"', 'source = "/src/OBP-Frontend"  # the monorepo')
    setup = load(path)
    assert setup.service("obp-api").may_change == ("release_notes.md", "scripts") and setup.service("portal").may_change == ()
    assert parse(tomllib.loads(to_toml(setup))).service("obp-api") == setup.service("obp-api")  # written back the same


def test_a_value_over_several_lines_gives_way_to_one(tmp_path):
    from senti.model import add_may_change
    path = tmp_path / "senti.toml"
    path.write_text(SETUP.replace('sonarcloud = "OpenBankProject_OBP-API"\n',
                                  'sonarcloud = "OpenBankProject_OBP-API"\nmay_change = [\n  "crates",\n]\n'))
    assert add_may_change(path, "obp-api", "release_notes.md") == ("crates", "release_notes.md")
    assert 'may_change = ["crates", "release_notes.md"]\n' in path.read_text()


@pytest.mark.parametrize("item", [".github/workflows/build.yml", ".github", ".env", "config/.env.local", "secrets/x",
                                  "certs/server.key", "app/db_password.txt", "../elsewhere", "/etc/passwd", "", "."])
def test_never_allowed_and_paths_outside_the_checkout_are_refused_and_change_nothing(tmp_path, item):
    from senti.model import add_may_change
    path = tmp_path / "senti.toml"
    path.write_text(SETUP)
    with pytest.raises(SetupError):
        add_may_change(path, "obp-api", item)
    assert path.read_text() == SETUP
    with pytest.raises(SetupError):
        parse(tomllib.loads(SETUP.replace('kind = "obp-api"\n', f'kind = "obp-api"\nmay_change = ["{item}"]\n')))


def test_always_allow_needs_the_services_own_table(tmp_path):
    from senti.model import add_may_change
    path = tmp_path / "senti.toml"
    path.write_text(SETUP)
    with pytest.raises(SetupError, match="no \\[\\[service\\]\\] table for api-manager"):
        add_may_change(path, "api-manager", "release_notes.md")
