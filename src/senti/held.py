"""What an AI run of Senti is held to, so that what it finds lands where it belongs.

The analyst looks at one instance; the source scanner reads one service's code. Each runs `uv run senti ...` commands, so Senti tells the commands what the run is held to, in the environment:

- SENTINEL_ONLY_INSTANCE: the analyst of that instance. Its commands may work on that instance only.
- SENTINEL_ONLY_SERVICE: the source scanner of that service's code. Its commands may work on that service's code findings only.

Each run writes its files in a work folder of its own (`work/<instance>/`, or `work/code-<service>/`), and `senti findings import` takes a file only from there, and only when the file names the instance or service it is about. So a run cannot import another run's file, nor put findings under another instance, whatever it is asked to do.

A finding about a service's code, rather than about what one instance did, belongs to the service: every instance of it runs that code, at one commit or another. It is kept with the service's first instance (code_home), chosen here and never by the run, and marked as a code finding (origin `code`). The page shows it on every instance of the service.
"""

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from .home import in_home

if TYPE_CHECKING:
    from .config import Config

ONLY_INSTANCE = "SENTINEL_ONLY_INSTANCE"
ONLY_SERVICE = "SENTINEL_ONLY_SERVICE"
CODE = "code"  # the origin of a finding about a service's code


class HeldError(Exception):
    """What a held run asked for that it may not do, in words for the run to read."""


def only_instance() -> str | None:
    return os.environ.get(ONLY_INSTANCE) or None


def only_service() -> str | None:
    return os.environ.get(ONLY_SERVICE) or None


def is_held() -> bool:
    return bool(only_instance() or only_service())


def instance_folder(name: str) -> Path:
    """The work folder of the analyst of instance `name`, made if it is not there."""
    folder = Path(in_home(f"work/{name}"))
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def code_folder(service: str) -> Path:
    """The work folder of the source scanner of `service`'s code, made if it is not there."""
    folder = Path(in_home(f"work/code-{service}"))
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def instance_env(config: "Config") -> dict[str, str]:
    """The environment of an analyst run of `config`'s instance."""
    return {"SENTINEL_INSTANCE": config.name, ONLY_INSTANCE: config.name}


def service_env(service: str) -> dict[str, str]:
    """The environment of a source scan of `service`'s code."""
    return {ONLY_SERVICE: service}


def code_home(configs: list["Config"], service: str) -> "Config | None":
    """The instance a service's code findings are kept with: its first instance, in the order of senti.toml."""
    return next((c for c in configs if c.service == service), None)


def check_instance(config: "Config") -> None:
    """Refuse, in a held run, an instance other than the one it is held to."""
    if (held := only_instance()) and config.name != held:
        raise HeldError(f"This run is held to the instance {held}: it may not work on {config.name}")
    if (held := only_service()) and config.service != held:
        raise HeldError(f"This run is held to the code of {held}: it may not work on {config.name}, an instance of {config.service}")


def check_service(service: str) -> None:
    """Refuse, in a held run, code findings of a service other than the one it is held to."""
    if only_instance():
        raise HeldError(f"This run is held to the instance {only_instance()}: it may not work on the code findings of {service}")
    if (held := only_service()) and service != held:
        raise HeldError(f"This run is held to the code of {held}: it may not work on the code of {service}")


def findings_file(path: str, config: "Config", service: str | None = None) -> list[dict]:
    """The findings in a file to import into `config`'s instance, or, with `service`, as that service's code findings.

    The file is {"instance": ..., "service": ..., "findings": [...]}, or for code findings {"service": ..., "origin": "code", "findings": [...]}. It must name where it is going, and in a held run it must be in the run's own work folder."""
    if only_service() and not service:
        raise HeldError(f"This run is held to the code of {only_service()}: import with --service {only_service()}")
    if is_held():
        folder = code_folder(service) if service else instance_folder(config.name)
        if folder.resolve() not in Path(path).resolve().parents:
            raise HeldError(f"Import a file from this run's own folder, {folder}, not {path}")
    with open(path) as fh:
        content = json.load(fh)
    if not isinstance(content, dict) or not isinstance(content.get("findings"), list):
        raise HeldError('The file must be {"instance": ..., "service": ..., "findings": [...]}, naming where the findings belong')
    if service:
        if content.get("service") != service or content.get("origin") != CODE or "instance" in content:
            raise HeldError(f'Code findings of {service} must be in a file saying {{"service": "{service}", "origin": "code"}}, '
                            f'with no instance, not service {content.get("service")!r}, origin {content.get("origin")!r}')
    elif content.get("instance") != config.name or content.get("service") != config.service:
        raise HeldError(f"This file is about instance {content.get('instance')!r} of {content.get('service')!r}; "
                        f"it can only be imported into the instance it names, not {config.name} of {config.service}")
    return content["findings"]
