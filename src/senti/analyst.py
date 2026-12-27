"""Runs the analyst (`.claude/agents/senti-analyst.md`) headless with Claude Code, on a schedule.

Once when Senti starts, then every `analyse_minutes`, but only when it is worth it: enough hours watched,
and something new since the last run (a new or rising signature, feedback from a person) or the last run is a
day old. An observation from a person (Add observation) is looked into on the next check, without waiting for data. Otherwise the check is recorded and no tokens are spent.

Each run is `claude -p --agent senti-analyst --output-format stream-json`. Its steps (tool calls and
short notes, never tool results) are stored in `analysis_steps` so the web page can show what it is doing.
The tools it may use are listed explicitly: `uv run senti ...`, read-only git, reading files, and writing
under `work/`. Only one run happens at a time, across processes.
"""

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .iso_controls import PROMPT as ISO_PROMPT
from .masking import KEY_FILE
from . import held, work
from .config import Config
from .context import WRITING, service_context
from .home import home
from .logs import about, for_instance
from .store import Store, now
from .summary import watched_seconds

logger = logging.getLogger(__name__)

AGENT = "senti-analyst"
AGENT_FILE = Path(".claude/agents") / f"{AGENT}.md"
CHECK_EVERY_SECONDS = 60
RERUN_ANYWAY_SECONDS = 86400
RISING_FACTOR = 2
RISING_MIN_COUNT = 5
STEP_TEXT_MAX = 300
FULL_TEXT_MAX = 4000  # a step of the full log (Fix this): a tool result, or what an edit changed
GIT_READ_COMMANDS = ("log", "show", "blame", "diff", "grep", "rev-parse")


def unavailable_reason(config: Config, scheduled: bool = True) -> str | None:
    """Why the analyst cannot run (on its schedule, if `scheduled`) from here, or None if it can."""
    if scheduled and config.analyse_minutes <= 0:
        return "Turned off (SENTINEL_ANALYSE_MINUTES=0)"
    if not shutil.which(config.claude_command):
        return f"Claude Code ({config.claude_command}) is not installed or not on PATH"
    if not (home() / AGENT_FILE).exists():
        return f"{home() / AGENT_FILE} not found: Senti's agent files are missing from its folder"
    if not config.obp_api_source or not Path(config.obp_api_source).is_dir():
        return f"No source checkout is set for {config.service}"
    return None


def whats_new(store: Store, since: int) -> list[str]:
    """Reasons to analyse again: what changed since `since` (the start of the last completed run)."""
    reasons = []
    new = store.db.execute(
        "SELECT COUNT(*) FROM signatures WHERE status = 'active' AND first_seen > ?", (since,)
    ).fetchone()[0]
    if new:
        reasons.append(f"{new} new problem{'s' if new != 1 else ''}")
    span = max(now() - since, 3600)
    rising = store.db.execute(
        """SELECT COUNT(*) FROM (
             SELECT o.signature_id,
                    SUM(CASE WHEN o.bucket_start >= :since THEN o.count ELSE 0 END) AS recent,
                    SUM(CASE WHEN o.bucket_start < :since THEN o.count ELSE 0 END) AS before
             FROM observations o JOIN signatures s ON s.id = o.signature_id
             WHERE s.status = 'active' AND s.first_seen <= :since AND o.bucket_start >= :from
             GROUP BY o.signature_id)
           WHERE recent >= :min AND recent >= :factor * before""",
        {"since": since, "from": since - span, "min": RISING_MIN_COUNT, "factor": RISING_FACTOR},
    ).fetchone()[0]
    if rising:
        reasons.append(f"{rising} rising")
    feedback = store.db.execute("SELECT COUNT(*) FROM feedback WHERE ts > ?", (since,)).fetchone()[0]
    if feedback:
        reasons.append(f"{feedback} response{'s' if feedback != 1 else ''} from people")
    return reasons


def decide(store: Store, config: Config) -> tuple[bool, str]:
    """Whether to run now, and why (or why not), in words for the web page."""
    ts = now()
    last = store.db.execute("SELECT MAX(started_at) FROM analysis_runs WHERE status = 'done'").fetchone()[0]
    # What a person noticed is looked into without waiting for hours of data: they have seen something already
    noticed = store.db.execute("SELECT COUNT(*) FROM noticed WHERE answered_at IS NULL AND ts > ?",
                               (last or 0,)).fetchone()[0]
    if noticed:
        return True, f"{noticed} observation{'s' if noticed != 1 else ''} from a person"
    watched = watched_seconds(store, ts - 6 * 3600, ts, config.poll_seconds) / 3600
    if watched < config.analyse_min_watch_hours and config.sources != ("code",):  # code alone has no data to wait for
        return False, f"Waiting for data: {watched:.1f} of {config.analyse_min_watch_hours:g}h watched"
    if last is None:
        return True, "First analysis"
    if ts - last >= RERUN_ANYWAY_SECONDS:
        return True, "Last analysis was a day ago"
    reasons = whats_new(store, last)
    if not reasons:
        return False, "Nothing new since the last analysis"
    return True, ", ".join(reasons)


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claim_run(store: Store, trigger: str) -> int | None:
    """Record a new run, unless one is already going (in any process). Returns its id, or None."""
    store.db.execute("BEGIN IMMEDIATE")
    try:
        for r in store.db.execute("SELECT id, pid FROM analysis_runs WHERE status = 'running'").fetchall():
            if pid_alive(r["pid"]):
                store.db.execute("ROLLBACK")
                return None
            store.db.execute(
                "UPDATE analysis_runs SET status = 'failed', ended_at = ?, error = 'Interrupted: Senti stopped' "
                "WHERE id = ?", (now(), r["id"]),
            )
        cur = store.db.execute(
            "INSERT INTO analysis_runs (started_at, trigger, status, pid) VALUES (?, ?, 'running', ?)",
            (now(), trigger, os.getpid()),
        )
        store.db.execute("COMMIT")
        return cur.lastrowid
    except BaseException:
        store.db.execute("ROLLBACK")
        raise


# An instance read only from its code (the code source): no logs, so the analyst reviews the code itself
CODE_ONLY = ("This instance is read only from its code: Senti cannot reach where it runs, so there are no logs, "
             "Telemetry or metrics, and coverage does not apply. Follow \"A service read only from its code\" in your "
             "instructions: review a few of its files and raise what you can point to in the code.\n\n")


def command(config: Config) -> list[str]:
    source = str(Path(config.obp_api_source).resolve())
    folder = held.instance_folder(config.name)  # this run's own: it writes and imports only there (held.py)
    tools = [*read_rules(source), f"Edit(work/{config.name}/**)", "Bash(uv run senti *)"]
    tools += [f"Bash(git -C {source} {c} *)" for c in GIT_READ_COMMANDS]
    prompt = (
        f"Run the Senti analysis of the instance `{config.name}`; every `uv run senti` command already reads its data. "
        f"Its source is at {source}; use that path literally (e.g. git -C {source} log ...), and never cd: read files "
        "by their full path with Read, Grep and Glob, so every command runs in Senti's folder. At least "
        f"{config.analyse_min_watch_hours:g}h of coverage is enough to go ahead.\n\n"
        f"Your work folder is {folder}: write your findings file there, as "
        f'{{"instance": "{config.name}", "service": "{config.service}", "findings": [...]}}. '
        "Senti imports only a file from that folder that names this instance and service, and your `uv run senti` "
        f"commands work on {config.name} only.\n\n"
        + (CODE_ONLY if config.sources == ("code",) else "")
        + service_context(config)
        + "\n\n" + ISO_PROMPT  # the control each finding relates to (iso_controls.py)
    )
    return [
        config.claude_command, "-p", prompt, "--agent", AGENT,
        "--output-format", "stream-json", "--verbose",
        "--permission-mode", "dontAsk", "--allowedTools", *tools, "--add-dir", source,
        "--strict-mcp-config",  # none of the user's MCP servers: the analyst needs only the tools above
        "--max-budget-usd", f"{config.analyse_budget_usd:g}",
    ]


def describe(event: dict, full: bool = False) -> list[tuple[str, str]]:
    """(kind, text) steps worth showing for one stream-json event. Tool results, and what an edit changed, only
    in the `full` log (Fix this); the analyst's steps never have them."""
    if event.get("type") == "system" and event.get("subtype") == "thinking_tokens":
        return [("thinking", "Thinking")]
    if full and event.get("type") == "user":
        results = []
        for block in event.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                content = block.get("content")
                text = content if isinstance(content, str) else "\n".join(
                    c.get("text", "") for c in content or [] if isinstance(c, dict))
                results.append(("result", (text.strip() or "(no output)")[:FULL_TEXT_MAX]))
        return results
    if event.get("type") != "assistant":
        return []
    steps = []
    for block in event.get("message", {}).get("content", []):
        if block.get("type") == "text" and block.get("text", "").strip():
            steps.append(("note", block["text"].strip()))
        elif block.get("type") == "tool_use":
            name, args = block.get("name", "?"), block.get("input", {})
            detail = {
                "Bash": args.get("command"),
                "Read": args.get("file_path"),
                "Write": args.get("file_path"),
                "Edit": args.get("file_path"),
                "Grep": " in ".join(filter(None, [args.get("pattern"), args.get("path")])),
                "Glob": args.get("pattern"),
            }.get(name) or json.dumps(args)
            if full and name == "Edit":
                detail += f"\n- {args.get('old_string', '')}\n+ {args.get('new_string', '')}"
            elif full and name == "Write":
                detail += f"\n{args.get('content', '')}"
            steps.append(("tool", f"{name}: {detail}"))
    return [(kind, text[:FULL_TEXT_MAX if full else STEP_TEXT_MAX]) for kind, text in steps]


def secret_rules() -> list[str]:
    """Deny rules for Senti's secrets, given to every Claude run: the .env file and its backups (credentials) and the
    key that masks log samples (masking.py). Senti's own code reads them; no run needs to, and a Read deny rule also
    keeps them out of Grep and Glob. A path that starts with // is absolute in a permission rule."""
    folder = str(home())
    paths = [f"/{folder}/.env*", f"/{folder}/{KEY_FILE}*"]  # the key, the new one while it is written, and its lock
    return [f"{tool}({path})" for path in paths for tool in ("Read", "Edit")]


SHIMS = Path(__file__).parent / "shims"  # the git that runs see (safegit.py), first on their PATH


def read_rules(*folders: str) -> list[str]:
    """Read, Grep and Glob in these folders only, for a run's allowed tools. The run's own folder (Senti's, where its
    work/ folder is) is readable as well; nothing else is, so a run steered by what it reads cannot read secrets
    elsewhere, such as a service's props or ~/.ssh. A path that starts with // is absolute in a permission rule."""
    return [f"{tool}(/{Path(folder).resolve()}/**)" for folder in folders for tool in ("Read", "Grep", "Glob")]


def run_env() -> dict[str, str]:
    """What every run's environment adds: shims/ first on PATH, so its git is safegit.py, which refuses the options
    that would run another program or write a file, and the real git for safegit.py to run."""
    wrapper = SHIMS / "git"
    if not os.access(wrapper, os.X_OK):  # an install that lost the file's mode
        wrapper.chmod(0o755)
    found = {"SENTI_REAL_GIT": git} if (git := shutil.which("git")) else {}
    return {"PATH": f"{SHIMS}{os.pathsep}{os.environ.get('PATH', '')}", **found}


def run_claude(cmd: list[str], env: dict, timeout_minutes: int, on_step, stopped: threading.Event,
               set_process=lambda process: None, full: bool = False, stdin_text: str | None = None,
               result_max: int = 2000) -> tuple[str | None, float | None, str | None, str | None]:
    """Run headless Claude Code to the end, passing each step to `on_step(kind, text)`.

    Returns (error, cost in USD, result text, model); error is None when it succeeded. `set_process` is told the
    process while it runs (and None after), so it can be stopped from another thread. `stdin_text` is sent on its
    standard input, for a prompt too long for the command line; the result text is cut at `result_max`."""
    error, cost, result, model = None, None, None, None
    timed_out = threading.Event()
    # The prompt goes on standard input, so its text is never read as an option
    if stdin_text is None and cmd[1:2] == ["-p"] and len(cmd) > 2:
        cmd, stdin_text = [*cmd[:2], *cmd[3:]], cmd[2]
    # Every run writes what a person reads in plain English, and may not read or change Senti's secrets
    cmd = [cmd[0], "--append-system-prompt", WRITING, "--disallowedTools", *secret_rules(), *cmd[1:]]
    try:
        with tempfile.TemporaryFile("w+") as stderr:
            process = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                text=True, start_new_session=True, env={**os.environ, **env, **run_env()},
                cwd=home(),  # so `work/` and `uv run senti` are Senti's own, whatever the caller's folder
            )
            set_process(process)
            if stdin_text is not None:  # written from its own thread, so a full pipe cannot block reading the output
                def send(pipe=process.stdin):
                    try:
                        pipe.write(stdin_text)
                        pipe.close()
                    except OSError:
                        pass
                threading.Thread(target=send, daemon=True).start()
            timer = threading.Timer(timeout_minutes * 60, lambda: (timed_out.set(), process.kill()))
            timer.start()
            try:
                for line in process.stdout:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("type") == "system" and event.get("subtype") == "init":
                        model = event.get("model")
                    if event.get("type") == "result":
                        cost = event.get("total_cost_usd")
                        result = (event.get("result") or "")[:result_max]
                        if event.get("is_error") or event.get("subtype") != "success":
                            # An error from the model's API (a usage limit, say) comes as "success" with its reason as the result
                            reason = result if event.get("subtype") == "success" else event.get("subtype")
                            error = f"Claude Code stopped: {reason or 'no reason given'}"
                        continue
                    for kind, text in describe(event, full):
                        on_step(kind, text)
                code = process.wait()
            finally:
                timer.cancel()
                set_process(None)
            stderr.seek(0)
            stderr_text = stderr.read().strip()
        if timed_out.is_set():
            error = f"Timed out after {timeout_minutes} minutes"
        elif stopped.is_set():
            error = "Interrupted: stopped"
        elif code != 0 and not error:
            error = (stderr_text or f"Claude Code exited with {code}")[:500]
    except OSError as e:
        error = f"Could not start Claude Code: {e}"[:500]
    return error, cost, result, model


def ask_command(config: Config, text: str, budget_usd: float) -> list[str]:
    """Headless Claude Code with no tools at all, for one question."""
    return [config.claude_command, "-p", text, "--output-format", "stream-json", "--verbose",
            "--permission-mode", "dontAsk", "--strict-mcp-config", "--max-budget-usd", f"{budget_usd:g}"]


def ask(config: Config, text: str, budget_usd: float, timeout_minutes: int = 5) -> tuple[str | None, str | None]:
    """One question to Claude with no tools at all (a judgement from the text given): (error, reply)."""
    error, _, result, _ = run_claude(ask_command(config, text, budget_usd), {}, timeout_minutes,
                                     lambda kind, step: None, threading.Event())
    return error, result


CHECK_PROMPT = "Reply with the single word OK."
CHECK_BUDGET_USD = 1


def check_claude(config: Config) -> dict:
    """Ask Claude Code one tiny question: proof that it is installed, logged in and reaches its model, which
    finding it on PATH (unavailable_reason) is not. Costs a few cents."""
    started = time.monotonic()
    if not shutil.which(config.claude_command):
        error, cost, result, model = f"Claude Code ({config.claude_command}) is not installed or not on PATH", None, None, None
    else:
        error, cost, result, model = run_claude(ask_command(config, CHECK_PROMPT, CHECK_BUDGET_USD), {}, 2,
                                                lambda kind, step: None, threading.Event())
    return {"ts": now(), "ok": error is None, "error": error, "model": model, "cost_usd": cost,
            "seconds": round(time.monotonic() - started, 1), "reply": (result or "")[:200]}


class Analyst:
    def __init__(self, config: Config, first_delay: int = 0):
        self.config = config
        self.first_delay = first_delay  # seconds from startup to the first scheduled check (see stagger)
        self.process: subprocess.Popen | None = None
        self._stop = threading.Event()

    def run(self, trigger: str, background: bool = False) -> int | None:
        """Run the analyst once, now (in a thread, if `background`). Returns the run id, or None if another run is going."""
        with about(self.config.obp_base_url):
            return self._run(trigger, background)

    def _run(self, trigger: str, background: bool) -> int | None:
        store = Store(self.config.db_path)
        try:
            run_id = claim_run(store, trigger)
        finally:
            store.close()
        if run_id is None:
            logger.info("Analysis already running elsewhere; not starting another")
            return None
        logger.info("Analysis #%s started (%s)", run_id, trigger)
        if background:
            for_instance(threading.Thread(target=self._execute_in_own_store, args=(run_id,),
                                          name=f"analysis-{self.config.name}", daemon=True),
                         self.config.obp_base_url).start()
        else:
            self._execute_in_own_store(run_id)
        return run_id

    def _execute_in_own_store(self, run_id: int) -> None:
        store = Store(self.config.db_path)  # opened in the thread that uses it
        try:
            self._execute(store, run_id)
        finally:
            store.close()

    def _execute(self, store: Store, run_id: int) -> None:
        def add_step(kind: str, text: str) -> None:
            last = store.db.execute(
                "SELECT kind FROM analysis_steps WHERE run_id = ? ORDER BY id DESC LIMIT 1", (run_id,)
            ).fetchone()
            if kind == "thinking" and last and last["kind"] == "thinking":
                return
            store.db.execute(
                "INSERT INTO analysis_steps (run_id, ts, kind, text) VALUES (?, ?, ?, ?)", (run_id, now(), kind, text)
            )
            store.commit()

        status, error, cost, result = "failed", None, None, None
        # Counts towards SENTINEL_ANALYSE_AT_ONCE; a scheduled one took its place already (take_turn)
        work.begin(ANALYSIS_WORK, self.config.name, started=time.time(), by="hand")
        try:
            error, cost, result, _ = run_claude(
                command(self.config), held.instance_env(self.config), self.config.analyse_timeout_minutes,
                add_step, self._stop, self._set_process)
            status = "failed" if error else "done"
        finally:
            store.db.execute(
                "UPDATE analysis_runs SET status = ?, ended_at = ?, cost_usd = ?, result = ?, error = ? WHERE id = ?",
                (status, now(), cost, result, error, run_id),
            )
            store.commit()
            work.end(ANALYSIS_WORK, self.config.name)
            logger.info("Analysis #%s %s%s", run_id, status, f": {error}" if error else "")

    def _set_process(self, process: subprocess.Popen | None) -> None:
        self.process = process

    def check(self, startup: bool) -> bool:
        """Decide whether to run now; run if so, when it is its turn (take_turn). Records the decision for the web
        page. True when it is due but waiting for its turn."""
        store = Store(self.config.db_path)
        try:
            go, reason = decide(store, self.config)
        finally:
            store.close()
        waits = take_turn(self.config) if go else None
        if not go:
            work.end(WAIT_WORK, self.config.name)  # no longer due: out of the line
        store = Store(self.config.db_path)
        try:
            store.set_state("analysis_check", {"ts": now(), "reason": waits or reason, "ran": go and not waits})
            store.commit()
        finally:
            store.close()
        if go and not waits and self.run(("At startup: " if startup else "") + reason) is None:
            work.end(ANALYSIS_WORK, self.config.name)  # another process is running it: give the place back
        return bool(waits)

    def schedule_forever(self) -> None:
        """First after `first_delay`, then every `analyse_minutes`. While waiting for enough data, look again every
        minute."""
        interval = self.config.analyse_minutes * 60
        due, startup = time.time() + self.first_delay, True
        while not self._stop.is_set():
            if time.time() >= due:
                try:
                    if self.check(startup):  # due, but waiting for its turn: look again in a minute, in its place
                        self._stop.wait(CHECK_EVERY_SECONDS)
                        continue
                except Exception:
                    logger.exception("Analysis check failed")
                store = Store(self.config.db_path)
                try:
                    check = store.get_state("analysis_check", {})
                    waiting = check.get("reason", "").startswith("Waiting for data")
                    store.set_state("analysis_next", None if waiting else int(time.time()) + interval)
                    store.commit()
                finally:
                    store.close()
                # The next run keeps its place in the stagger (`due` + interval), and never comes sooner than a minute
                # from now, even after a run that took longer than the interval
                due = time.time() + CHECK_EVERY_SECONDS if waiting else max(due + interval, time.time() + CHECK_EVERY_SECONDS)
                startup = False
            self._stop.wait(CHECK_EVERY_SECONDS)

    def start(self) -> threading.Thread:
        thread = for_instance(threading.Thread(target=self.schedule_forever, name=f"analyst-{self.config.name}",
                                               daemon=True), self.config.obp_base_url)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
        process = self.process
        if process and process.poll() is None:
            process.terminate()


def stagger(position: int, count: int, config: Config) -> int:
    """Seconds from startup to the first scheduled check of the instance at `position` of `count`: spread evenly over
    one interval, so that the analysts do not all start at once, and their runs stay spread out after that."""
    return round(position * config.analyse_minutes * 60 / max(count, 1))


def staggered(configs: list[Config]) -> dict[str, int]:
    """Each instance's first delay (stagger), spread over only the analysts that can run on a schedule: one that cannot
    takes no place, so the others are as far apart as they can be. One interval for all, so they stay that far apart."""
    able = [c for c in configs if not unavailable_reason(c)]
    return {c.name: stagger(position, len(able), c) for position, c in enumerate(able)}


# Turns: at most `analyse_at_once` analyses run at once over every instance (work.py, so any process sees them). A
# scheduled one that is due when they are all taken waits, the longest waiting first; one asked for by hand never waits.
ANALYSIS_WORK = "analysis"  # an analysis running, by instance
WAIT_WORK = "analysis-wait"  # a scheduled analysis due and waiting for its turn, by instance, with when it began to wait
_turns = threading.Lock()  # two analysts of this process never take the last free place together


def take_turn(config: Config) -> str | None:
    """None when the scheduled analysis may run now, its place taken; otherwise why it waits, in words for the page.
    It waits in line until a place is free and no analyst has waited longer."""
    with _turns:
        if work.get(WAIT_WORK, config.name) is None:
            work.begin(WAIT_WORK, config.name, since=time.time())
        waiting = work.running(WAIT_WORK)
        since = waiting.get((config.name, 0), {}).get("since", time.time())
        ahead = sum(1 for (name, _), p in waiting.items() if name != config.name and p.get("since", 0) < since)
        running = len(work.running(ANALYSIS_WORK))
        if running + ahead < config.analyse_at_once:
            work.end(WAIT_WORK, config.name)
            work.begin(ANALYSIS_WORK, config.name, started=time.time(), by="schedule")
            return None
    analyses = f"{running} {'analysis is' if running == 1 else 'analyses are'} running"
    longer = f", and {ahead} {'has' if ahead == 1 else 'have'} waited longer" if ahead else ""
    return (f"Due, and waiting for its turn: {analyses} (at most {config.analyse_at_once} at once, "
            f"SENTINEL_ANALYSE_AT_ONCE){longer}. It starts as soon as a place is free.")


def start_scheduler(config: Config, first_delay: int = 0, analyst: Analyst | None = None) -> Analyst | None:
    """Start the analyst's schedule in the background, or log why it cannot run. `analyst` is the one the page
    already holds, if any, so that its runs and the scheduled ones are the same analyst's."""
    with about(config.obp_base_url):
        return _start_scheduler(config, first_delay, analyst)


def _start_scheduler(config: Config, first_delay: int = 0, analyst: Analyst | None = None) -> Analyst | None:
    reason = unavailable_reason(config)
    store = Store(config.db_path)
    try:
        store.set_state("analysis_unavailable", reason)
        store.commit()
    finally:
        store.close()
    if reason:
        logger.warning("Analyst not scheduled: %s", reason)
        return None
    analyst = analyst or Analyst(config)
    analyst.first_delay = first_delay
    store = Store(config.db_path)
    try:
        store.set_state("analysis_next", int(time.time()) + first_delay)  # the page shows when the first run is
        store.commit()
    finally:
        store.close()
    analyst.start()
    first = "at startup" if not first_delay else time.strftime("first at %H:%M:%S", time.localtime(time.time() + first_delay))
    logger.info("Analyst scheduled: %s, then every %s min, at most %s analyses at once", first, config.analyse_minutes,
                config.analyse_at_once)
    return analyst
