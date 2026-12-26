"""Recheck states: whether an instance's findings and fixes say what is true now, checked against its checkout and
SonarCloud, without Claude. It records what a person did outside Senti's page: a staged fix committed or taken out with
git, and a by-hand script run and committed after Senti took its fix as reverted. It also starts a SonarCloud read, which
marks fixed the findings SonarCloud no longer reports. It says in whole sentences what it changed."""

import json

from . import fixer, sonar, wanted
from .config import Config
from .store import Store

COMMITS_LOOKED_AT = 200  # the latest commits to a fix's files that are looked through for one after the fix


def _fix_states(config: Config) -> dict[int, tuple[str | None, str]]:
    """Each finding's fix status and status, by number, for telling what a check changed."""
    store = Store(config.db_path)
    try:
        return {r["id"]: (r["fix_status"], r["status"]) for r in store.db.execute("SELECT id, fix_status, status FROM findings")}
    finally:
        store.close()


def _commit_after(source: str, files: list[str], since: int) -> tuple[str, str, str] | None:
    """The first commit at or after `since` in which every one of `files` was changed, with the checkout's branch and the
    commit's subject, or None. Only when the files have no uncommitted changes: until then the change is not committed."""
    if not files or fixer.git(source, "status", "--porcelain", "--", *files):
        return None
    changed: dict[str, set[str]] = {}  # each commit since, with the fix's files it changed
    order: list[tuple[int, str]] = []
    out = fixer.git(source, "log", f"-n{COMMITS_LOOKED_AT}", "--format=@%H %ct", "--name-only", "--", *files)
    sha = None
    for line in out.splitlines():
        if line.startswith("@"):
            sha, when = line[1:].split()
            if int(when) >= since:
                changed[sha] = set()
                order.append((int(when), sha))
            else:
                sha = None
        elif line.strip() and sha:
            changed[sha].add(line.strip())
    # The change may be spread over several commits: the last of them, once all the files are covered
    covered: set[str] = set()
    for _, sha in sorted(order):
        covered |= changed[sha]
        if covered >= set(files):
            subject = fixer.git(source, "log", "-1", "--format=%s", sha)
            return sha[:9], fixer.git(source, "rev-parse", "--abbrev-ref", "HEAD"), subject
    return None


def _by_hand_committed(config: Config) -> list[str]:
    """Record as committed each reverted fix made by a by-hand script whose files were all changed in commits after it.
    Only by-hand fixes: Senti staged nothing of them, so it could not see the person run the script and commit it. A fix
    the person reverted for real and then changed by other commits is not one of them."""
    store = Store(config.db_path)
    try:
        rows = store.db.execute(
            "SELECT id, title, fix, fix_at, fix_files, fix_by_hand, status FROM findings "
            "WHERE fix_status = 'discarded' AND fix_by_hand IS NOT NULL AND fix_by_hand != ''").fetchall()
    finally:
        store.close()
    said = []
    for row in rows:
        found = _commit_after(config.obp_api_source, json.loads(row["fix_files"] or "[]"), row["fix_at"] or 0)
        if not found:
            continue
        sha, branch, subject = found
        already_fixed = row["status"] == "fixed"
        fixer._record(config, row["id"], "committed", f"{sha} on {branch}: {subject}",
                      None if already_fixed else f"Fix this: committed {sha} on {branch} (its by-hand script): {subject}",
                      message=subject, patch=None)
        said.append(f"#{row['id']} ({row['title']}): its by-hand script was run and committed in {sha} on {branch}, "
                    f"“{subject}”, so its fix is now recorded as committed rather than reverted"
                    + ("." if already_fixed else ", and the finding as fixed."))
    return said


def recheck(configs: list[Config], config: Config) -> dict:
    """Check the instance's findings and fixes against its checkout and SonarCloud, and say what changed."""
    source = config.obp_api_source
    if not source or fixer.run_git(source, "rev-parse", "--git-dir").returncode != 0:
        return {"changed": [], "sonarcloud": None,
                "summary": f"{config.name} has no git checkout to check its fixes against: set its service's source in senti.toml."}
    before = _fix_states(config)
    fixer.settle(config)  # staged fixes committed or taken out with git
    wanted.settle(config)
    after = _fix_states(config)
    said = []
    for number, (fix_status, _) in after.items():
        if before.get(number, (None, None))[0] == "staged" and fix_status in ("committed", "discarded"):
            said.append(f"#{number}: its staged fix was {'committed' if fix_status == 'committed' else 'taken out'} "
                        "outside Senti's page, and is now recorded so.")
    said += _by_hand_committed(config)
    sonar_said = None
    if config.sonarcloud_project:
        sonar.scan(configs, config)  # in the background: what it marks fixed shows as it finishes
        sonar_said = (f"Senti is reading SonarCloud ({config.sonarcloud_project}) now. Findings it no longer reports "
                      "move to Fixed when the read finishes, in a minute or two.")
    return {"changed": said, "sonarcloud": sonar_said,
            "summary": (f"{len(said)} finding{' was' if len(said) == 1 else 's were'} put right." if said
                        else "Every fix was already recorded as it is in the checkout.")}
