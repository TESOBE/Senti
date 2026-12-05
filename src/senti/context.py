"""What every AI run is told about the service it works on: its name, kind, instance, environment and where its
source is, then what Senti knows about that kind of code (the kind's notes) and about this service (its notes in
senti.toml, or a pack's: every OBP app's), what holds for cryptography in any service, and last what the person wants Senti to focus on (focus.py). Generic agents
and prompts say "the service"; this says which. The person's open goals (goals.py) come after the focus."""

from pathlib import Path

from . import focus
from .config import Config
from .kinds import kind_of, notes
from .store import Store

# What every run is told about cryptography, whatever the service: what quantum computers break, and what to do.
CRYPTOGRAPHY = "About cryptography, in any service:\n" + notes(Path(__file__).parent / "notes" / "cryptography.md")
# How every AI run writes what a person reads (analyst.run_claude appends it to each run's system prompt)
WRITING = notes(Path(__file__).parent / "notes" / "writing.md")


def service_context(config: Config) -> str:
    kind = kind_of(config.kind)
    source = str(Path(config.obp_api_source).resolve()) if config.obp_api_source else "not set"
    parts = [f"The service `{config.service}` is of the kind `{kind.name}`: {kind.description} "
             f"This is its instance `{config.name}` in the {config.environment} environment, at "
             f"{config.obp_base_url}{config.monitoring_path}. Its source code is at {source}."]
    if kind.notes:
        parts.append(f"About {kind.name} code:\n{kind.notes}")
    if config.service_notes:
        parts.append(f"About {config.service}:\n{config.service_notes}")
    parts.append(CRYPTOGRAPHY)
    if wanted := focus.get([config], config.service):
        parts.append(focus_text(config.service, wanted))
    store = Store(config.db_path)
    try:
        aims = store.open_goals()
    finally:
        store.close()
    if aims:
        parts.append(goals_text(config.service, aims))
    return "\n\n".join(parts)


def goals_text(service: str, aims: list[str]) -> str:
    return (f"The person's goals for {service}: medium to long term aims, in their words. Prefer work that moves "
            "towards them, and set `in_focus` true on a finding that stands in the way of one or would move towards "
            "it:\n" + "\n".join(f"- {aim}" for aim in aims))


def focus_text(service: str, wanted: str) -> str:
    return (f"The person's focus for {service}, in their words (look into what it names first, and set `in_focus` "
            f"on each finding: true when it falls within it, false when not):\n{wanted}")
