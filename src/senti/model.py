"""What Senti watches: services, each built from its own repository, the environments they run in, and their
instances. The names follow OpenTelemetry's resource attributes: system (service.namespace), service
(service.name), environment (deployment.environment.name) and instance (service.instance.id).

The setup is read from `senti.toml` in Senti's folder (home.py), or the file named by SENTI_SETUP. Secrets are never in it: an instance names the prefix of its OIDC client settings in the environment (`credentials = "LOCAL_OIDC"` reads LOCAL_OIDC_CLIENT_ID, LOCAL_OIDC_CLIENT_SECRET and LOCAL_OIDC_ISSUER). Without the file, the setup comes from the environment as before (SENTINEL_INSTANCES and the settings prefixed with each instance's name), which is deprecated, and `senti config import-env` writes that setup to the file once. The rule: senti.toml says what Senti watches, and .env holds secrets and tuning (README.md, Configuration).

A service's kind says what its code is: how its log lines read, what the analyst is told about it, and how a fix is
built. What Senti learns from the person's responses is kept per kind.
"""

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .home import in_home
from .kinds import KINDS
from .sources.monitoring import on_this_machine

SETUP_FILE = "senti.toml"
LOKI_LEVELS_FROM = ("text", "detected_level")
NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ENV_PREFIX = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Listed as instances: OBP-API (read through the obp source, and Prometheus or Loki if its service says so), any
# service read only through Prometheus and Loki, and Senti itself (read through the senti source, with no credentials). The OBP apps are not listed: they are found in their OBP-API
# instance's app directory (discover = true), and use its OIDC client.
OBP_API = "obp-api"


class SetupError(Exception):
    pass


@dataclass(frozen=True)
class Service:
    name: str  # service.name
    kind: str
    repository: str = ""  # vcs.repository.url.full, e.g. https://github.com/OpenBankProject/OBP-API
    source: str = ""  # the local checkout Senti reads (and stages fixes in)
    sonarcloud: str = ""  # its SonarCloud project key
    image: str = ""  # its published container image, scanned for known vulnerabilities (images.py)
    notes: str = ""  # added to what the analyst is told about this service
    sources: tuple[str, ...] = ()  # where its data is read from (sources/), first first; () = its kind's usual one
    workflows: tuple[str, ...] = ()  # the GitHub Actions workflows of the repository its checkout pushes to that
                                     # Senti checks (build.py), by name; () = all of them
    folder: str = ""  # where its code is in the checkout, when the checkout holds more (a monorepo); "" at the top
    # An app of OBP-API's that the OBP pack does not know (packs/obp/app_directory.py): the app directory entry that
    # gives its URL, such as public_ogcr_app_url, and where it serves its log-cache and telemetry endpoints. Senti then
    # finds it in each OBP-API instance's app directory and reads it like the OBP apps.
    app_directory: str = ""
    monitoring_path: str = ""
    # What Fix this may change besides its kind's folders: folders and files, from the root of its checkout, such as
    # "crates" or "release_notes.md". The "Always allow" button beside a by-hand fix adds to it (add_may_change).
    may_change: tuple[str, ...] = ()

    @property
    def github_repo(self) -> str:
        """owner/name, if the repository is on GitHub; "" otherwise."""
        match = re.match(r"^https://github\.com/([^/]+/[^/]+?)(?:\.git)?/?$", self.repository)
        return match.group(1) if match else ""


@dataclass(frozen=True)
class Environment:
    name: str  # deployment.environment.name: local, test, staging, production, or the team's own words


@dataclass(frozen=True)
class Instance:
    id: str  # service.instance.id; also names its database (sentinel-<id>.db) and digests (digests/<id>)
    service: str
    environment: str
    url: str  # "" for Senti itself (read only from the senti source): its own page's address is used
    credentials: str = ""  # the prefix of its OIDC client settings in the environment
    discover: bool = True  # also watch the apps listed in its app directory, in the same environment
    prometheus: str = ""  # its series in Prometheus, as label matchers: job="obp-api",instance="localhost:9464"
    loki: str = ""  # its log streams in Loki, as a stream selector: {app="obp-api",env="local"}


@dataclass(frozen=True)
class Peer:
    name: str  # what the page calls it, e.g. Hongwei
    user_id: str  # its OBP user ID on the Signal instance: only messages from this user are read


@dataclass(frozen=True)
class Signal:
    """[signal]: talking to other people's Sentis through an OBP-API's Signal channels (signal.py). Optional: Senti works the same without it."""
    url: str  # the OBP-API both Sentis reach, e.g. https://apisandbox.openbankproject.com
    credentials: str  # the prefix of this Senti's own OIDC client settings there, e.g. SIGNAL_OIDC
    name: str  # what peers call this Senti, e.g. Simon's Senti
    channel: str = "senti"
    peers: tuple[Peer, ...] = ()


@dataclass(frozen=True)
class Setup:
    system: str = ""  # service.namespace
    services: tuple[Service, ...] = ()
    environments: tuple[Environment, ...] = ()  # in order, from a developer's machine to production
    instances: tuple[Instance, ...] = ()
    path: str = ""  # the file it was read from; "" when it came from the environment
    prometheus_url: str = ""  # [prometheus] url: the Prometheus server Senti queries
    loki_url: str = ""  # [loki] url: the Loki server Senti queries
    loki_tenant: str = ""  # [loki] tenant: sent as X-Scope-OrgID, for a Loki that has auth_enabled
    loki_level_from: str = "text"  # [loki] level_from: "text" (the level word in the line) or "detected_level" (Loki 3's)
    signal: Signal | None = None  # [signal], if set
    by_service: dict = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self):
        self.by_service.update({s.name: s for s in self.services})

    def service(self, name: str) -> Service | None:
        return self.by_service.get(name)

    def instance(self, instance_id: str) -> Instance | None:
        return next((i for i in self.instances if i.id == instance_id), None)


NO_URL_SOURCES = ("senti", "code")  # sources that read nothing over the network


def needs_no_url(service: Service) -> bool:
    """Whether the service's instances need no url or credentials: Senti itself (the senti source), or a service whose code alone Senti reads (the code source)."""
    return bool(service.sources) and all(s in NO_URL_SOURCES for s in service.sources)


# What a fix is never allowed to change, whatever may_change says: CI workflows (they run with the repository's secrets),
# git's own folder, and anything that holds a key, password or secret. Changes to them stay by-hand scripts to read.
NEVER_MAY_CHANGE = re.compile(r"(^|/)(\.git|\.github/workflows|\.env[^/]*|secrets?)(/|$)"
                              r"|\.(pem|key|p12|pfx|jks|keystore)$|(^|/)[^/]*(secret|credential|password)[^/]*$",
                              re.IGNORECASE)


def may_change_refusal(path: str) -> str | None:
    """Why `path` cannot go in a service's may_change, in a sentence, or None if it can."""
    if not path or path in (".", "/") or path.startswith(("/", "~")) or ".." in path.split("/") or "\\" in path:
        return f"{path or 'An empty path'} is not a folder or file inside the checkout: give it from the checkout's root, such as release_notes.md."
    if path == ".github" or NEVER_MAY_CHANGE.search(path):
        return (f"Senti never lets a fix change {path}: CI workflows, git's own files and anything holding a key, "
                "password or secret stay by-hand changes for you to read first.")
    return None


def setup_path() -> Path:
    return Path(in_home(os.environ.get("SENTI_SETUP") or SETUP_FILE))


def _text(table: dict, key: str, where: str, required: bool = False) -> str:
    value = table.get(key, "")
    if not isinstance(value, str):
        raise SetupError(f"{where}: {key} must be text")
    if required and not value.strip():
        raise SetupError(f"{where}: {key} is missing")
    return value.strip()


def _name(table: dict, key: str, where: str) -> str:
    value = _text(table, key, where, required=True)
    if not NAME.match(value):
        raise SetupError(f"{where}: {key} {value!r} must be lower case letters, digits and -")
    return value


def _tables(data: dict, key: str) -> list[dict]:
    tables = data.get(key, [])
    if not isinstance(tables, list) or not all(isinstance(t, dict) for t in tables):
        raise SetupError(f"[[{key}]] must be a list of tables")
    return tables


def parse(data: dict, path: str = "") -> Setup:
    """A setup from the parsed TOML, checked: every name unique, every reference to something defined."""
    known = {"system", "service", "environment", "instance", "prometheus", "loki", "signal"}
    if unknown := sorted(set(data) - known):
        raise SetupError(f"Unknown section {', '.join(unknown)}: use {', '.join(sorted(known))}")
    system = data.get("system", {})
    if not isinstance(system, dict):
        raise SetupError("[system] must be a table")

    services = []
    for n, t in enumerate(_tables(data, "service"), 1):
        where = f"service {n}"
        name = _name(t, "name", where)
        where = f"service {name}"
        kind = _text(t, "kind", where, required=True)
        if kind not in KINDS:
            raise SetupError(f"{where}: kind {kind!r} is not one Senti knows ({', '.join(KINDS)})")
        sources = t.get("sources", [])
        if not isinstance(sources, list) or not all(isinstance(x, str) and NAME.match(x) for x in sources):
            raise SetupError(f'{where}: sources must be a list of source names, e.g. ["obp", "prometheus"]')
        workflows = t.get("workflows", [])
        if not isinstance(workflows, list) or not all(isinstance(x, str) and x.strip() for x in workflows):
            raise SetupError(f'{where}: workflows must be a list of GitHub Actions workflow names, e.g. ["Build"]')
        folder = _text(t, "folder", where).strip("/")
        if folder.startswith("~") or ".." in folder.split("/") or "\\" in folder:
            raise SetupError(f'{where}: folder must be a folder inside its source, e.g. "server", not {folder!r}')
        app_directory = _text(t, "app_directory", where)
        if app_directory and not re.fullmatch(r"public_[a-z0-9_]+_url", app_directory):
            raise SetupError(f'{where}: app_directory must be an app directory entry, e.g. "public_ogcr_app_url"')
        monitoring_path = _text(t, "monitoring_path", where)
        if monitoring_path and not re.fullmatch(r"(/[A-Za-z0-9_-]+)+", monitoring_path):
            raise SetupError(f'{where}: monitoring_path must be a path, e.g. "/monitoring"')
        if monitoring_path and not app_directory:
            raise SetupError(f"{where}: monitoring_path needs app_directory")
        may_change = t.get("may_change", [])
        if not isinstance(may_change, list) or not all(isinstance(x, str) for x in may_change):
            raise SetupError(f'{where}: may_change must be a list of folders and files, e.g. ["crates", "release_notes.md"]')
        may_change = [x.strip().rstrip("/") for x in may_change]
        for x in may_change:
            if refusal := may_change_refusal(x):
                raise SetupError(f"{where}: may_change: {refusal}")
        services.append(Service(name, kind, *(_text(t, k, where) for k in
                                              ("repository", "source", "sonarcloud", "image", "notes")),
                                tuple(sources), tuple(x.strip() for x in workflows), folder, app_directory,
                                monitoring_path, tuple(dict.fromkeys(may_change))))

    environments = [Environment(_name(t, "name", f"environment {n}"))
                    for n, t in enumerate(_tables(data, "environment"), 1)]

    instances = []
    for n, t in enumerate(_tables(data, "instance"), 1):
        where = f"instance {n}"
        service, environment = _name(t, "service", where), _name(t, "environment", where)
        instance_id = _name(t, "id", where) if "id" in t else f"{service}-{environment}"
        where = f"instance {instance_id}"
        credentials = _text(t, "credentials", where)
        if credentials and not ENV_PREFIX.match(credentials):
            raise SetupError(f"{where}: credentials {credentials!r} must be the prefix of environment variables, "
                             "in capitals, e.g. PRODUCTION_OIDC")
        discover = t.get("discover", True)
        if not isinstance(discover, bool):
            raise SetupError(f"{where}: discover must be true or false")
        instances.append(Instance(instance_id, service, environment, _text(t, "url", where).rstrip("/"),
                                  credentials, discover, _text(t, "prometheus", where), _text(t, "loki", where)))

    for label, names in (("service", [s.name for s in services]), ("environment", [e.name for e in environments]),
                         ("instance", [i.id for i in instances])):
        if len(set(names)) != len(names):
            raise SetupError(f"Two {label}s have the same name: {', '.join(sorted({x for x in names if names.count(x) > 1}))}")
    servers = {}
    for section in ("prometheus", "loki"):
        table = data.get(section, {})
        if not isinstance(table, dict):
            raise SetupError(f"[{section}] must be a table")
        servers[section] = _text(table, "url", f"[{section}]").rstrip("/")
    loki = data.get("loki", {})
    level_from = _text(loki, "level_from", "[loki]") or "text"
    if level_from not in LOKI_LEVELS_FROM:
        raise SetupError(f"[loki]: level_from must be {' or '.join(LOKI_LEVELS_FROM)}, not {level_from!r}")

    by_name = {s.name: s for s in services}
    for i in instances:
        if i.service not in by_name:
            raise SetupError(f"instance {i.id}: there is no service {i.service!r}")
        if i.environment not in {e.name for e in environments}:
            raise SetupError(f"instance {i.id}: there is no environment {i.environment!r}")
        service = by_name[i.service]
        if not i.url and not needs_no_url(service):
            raise SetupError(f"instance {i.id}: url is missing")
        if "monitoring" in service.sources and not on_this_machine(i.url):
            raise SetupError(f"instance {i.id}: its service reads monitoring, which has no sign-in, so its url must be on "
                             f"this machine (localhost or 127.0.0.1), not {i.url}")
        if "obp-app" in service.sources:
            raise SetupError(f"instance {i.id}: OBP apps are found in their OBP-API instance's app directory "
                             "(discover = true), not listed")
        if service.kind != OBP_API and (not service.sources or "obp" in service.sources):
            raise SetupError(f"instance {i.id}: a {service.kind} service is read from Prometheus, Loki or its /monitoring endpoints: give "
                             f"service {service.name} sources, e.g. [\"prometheus\", \"loki\"] or [\"monitoring\"], [\"code\"] to read only its code (or [\"senti\"] for Senti itself)")
        for section in ("prometheus", "loki"):
            if section in service.sources and not getattr(i, section):
                raise SetupError(f"instance {i.id}: its service reads {section}: say which of its data is this "
                                 f"instance's ({section} = ...)")
            if section in service.sources and not servers[section]:
                raise SetupError(f"[{section}] url is missing: service {service.name} reads {section}")
    return Setup(_text(system, "name", "[system]"), tuple(services), tuple(environments), tuple(instances), path,
                 servers["prometheus"], servers["loki"], _text(loki, "tenant", "[loki]"), level_from,
                 _signal(data.get("signal")))


CHANNEL = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")  # what OBP-API accepts as a Signal channel's name


def _signal(table) -> Signal | None:
    """[signal] and its [[signal.peer]] tables, checked; None when there is no [signal]."""
    if table is None:
        return None
    if not isinstance(table, dict):
        raise SetupError("[signal] must be a table")
    where = "[signal]"
    url = _text(table, "url", where, required=True).rstrip("/")
    if not url.startswith(("https://", "http://")):
        raise SetupError(f"{where}: url must start with https:// (or http:// for a local OBP-API)")
    credentials = _text(table, "credentials", where, required=True)
    if not ENV_PREFIX.match(credentials):
        raise SetupError(f"{where}: credentials {credentials!r} must be the prefix of environment variables, in capitals, e.g. SIGNAL_OIDC")
    channel = _text(table, "channel", where) or "senti"
    if not CHANNEL.match(channel):
        raise SetupError(f"{where}: channel {channel!r} may have only letters, digits, '.', '_' and '-'")
    peers = []
    for n, t in enumerate(_tables(table, "peer"), 1):
        name, user_id = _text(t, "name", f"[[signal.peer]] {n}", True), _text(t, "user_id", f"[[signal.peer]] {n}", True)
        peers.append(Peer(name, user_id))
    if len({p.user_id for p in peers}) != len(peers):
        raise SetupError(f"{where}: two peers have the same user_id")
    return Signal(url, credentials, _text(table, "name", where, required=True), channel, tuple(peers))


def load(path: Path | None = None) -> Setup | None:
    """The setup in senti.toml (or SENTI_SETUP), or None if there is no such file."""
    path = path or setup_path()
    if not path.is_file():
        return None
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise SetupError(f"{path} is not valid TOML: {e}") from e
    return parse(data, str(path))


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def to_toml(setup: Setup) -> str:
    """The setup as senti.toml. Only settings that are set are written."""
    out = ["# What Senti watches. Secrets stay in .env: each instance names the prefix of its OIDC client settings.",
           ""]
    if setup.system:
        out += ["[system]", f"name = {_quoted(setup.system)}", ""]
    for s in setup.services:
        out += ["[[service]]", f"name = {_quoted(s.name)}", f"kind = {_quoted(s.kind)}"]
        out += [f"{k} = {_quoted(getattr(s, k))}" for k in ("repository", "source", "folder", "sonarcloud", "image", "notes",
                                                                 "app_directory", "monitoring_path")
                if getattr(s, k)]
        out += [f"{k} = [{', '.join(_quoted(x) for x in getattr(s, k))}]" for k in ("sources", "workflows", "may_change")
                if getattr(s, k)]
        out.append("")
    for section in ("prometheus", "loki"):
        if url := getattr(setup, f"{section}_url"):
            out += [f"[{section}]", f"url = {_quoted(url)}"]
            if section == "loki":
                out += [f"{k} = {_quoted(v)}" for k, v in (("tenant", setup.loki_tenant),
                                                           ("level_from", setup.loki_level_from)) if v and v != "text"]
            out.append("")
    if g := setup.signal:
        out += ["[signal]", f"url = {_quoted(g.url)}", f"credentials = {_quoted(g.credentials)}", f"name = {_quoted(g.name)}",
                f"channel = {_quoted(g.channel)}", ""]
        for peer in g.peers:
            out += ["[[signal.peer]]", f"name = {_quoted(peer.name)}", f"user_id = {_quoted(peer.user_id)}", ""]
    for e in setup.environments:
        out += ["[[environment]]", f"name = {_quoted(e.name)}", ""]
    for i in setup.instances:
        out += ["[[instance]]", f"id = {_quoted(i.id)}", f"service = {_quoted(i.service)}",
                f"environment = {_quoted(i.environment)}", *([f"url = {_quoted(i.url)}"] if i.url else [])]
        if i.credentials:
            out.append(f"credentials = {_quoted(i.credentials)}")
        out += [f"{k} = {_quoted(getattr(i, k))}" for k in ("prometheus", "loki") if getattr(i, k)]
        out += [f"discover = {'true' if i.discover else 'false'}", ""]
    return "\n".join(out)


MAY_CHANGE_LINE = re.compile(r"^\s*may_change\s*=")
TABLE_LINE = re.compile(r"^\s*\[")
NAME_LINE = re.compile(r'^\s*name\s*=\s*"([^"]*)"')
ANCHOR_LINE = re.compile(r"^\s*(source|folder|repository|kind|name)\s*=")


def add_may_change(path: Path, service: str, item: str) -> tuple[str, ...]:
    """Add `item` to the service's may_change in senti.toml, leaving the rest of the file as it was, comments and all.
    Returns the service's may_change as it is now. Raises SetupError when it cannot, saying why; the file is then
    unchanged."""
    item = item.strip().rstrip("/")
    if refusal := may_change_refusal(item):
        raise SetupError(refusal)
    text = path.read_text()
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.strip() == "[[service]]"]
    block = None
    for start in starts:
        end = next((j for j in range(start + 1, len(lines)) if TABLE_LINE.match(lines[j])), len(lines))
        if any((m := NAME_LINE.match(lines[j])) and m.group(1) == service for j in range(start + 1, end)):
            block = (start, end)
    if block is None:
        raise SetupError(f"senti.toml has no [[service]] table for {service}: add one with its name and kind, then try again.")
    start, end = block
    current = next(s for s in parse(tomllib.loads(text), str(path)).services if s.name == service).may_change
    if item in current:
        return current
    wanted = (*current, item)
    line = f"may_change = [{', '.join(_quoted(x) for x in wanted)}]\n"
    found = next((j for j in range(start + 1, end) if MAY_CHANGE_LINE.match(lines[j])), None)
    if found is not None:
        # The old value, which may run over several lines, gives way to the one line
        last = found
        while "]" not in lines[last].split("#", 1)[0] and last + 1 < end:
            last += 1
        lines[found:last + 1] = [line]
    else:
        anchor = max(j for j in range(start + 1, end) if ANCHOR_LINE.match(lines[j]))
        lines.insert(anchor + 1, "# What Fix this may change besides its kind's folders (Always allow, beside a by-hand fix, adds to it)\n" + line)
    changed = "".join(lines)
    after = next(s for s in parse(tomllib.loads(changed), str(path)).services if s.name == service).may_change
    if after != wanted:
        raise SetupError(f"Senti could not add {item} to may_change for {service} in senti.toml without changing more; add it by hand.")
    temporary = path.with_name(path.name + ".saving")
    temporary.write_text(changed)
    os.chmod(temporary, path.stat().st_mode & 0o777)
    os.replace(temporary, path)
    return after
