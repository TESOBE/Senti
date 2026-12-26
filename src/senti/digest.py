"""The digest: the only thing Senti shows people. Its rules keep Senti from overwhelming them.

- It is written only after enough hours of watching since the last digest.
- It holds at most `digest_size` suggestions, and no more than `max_per_week` in any 7 days.
- A finding must clear `min_priority`, and its signatures must have shown up in more than one bucket.
- Nothing already suggested, accepted, acted on, dismissed or fixed is suggested again; "later" waits out its snooze.
- If nothing qualifies, the digest says so. That is a good outcome.
- To review holds between `min_to_review` and `max_to_review` findings: a digest never takes it above the most, and when it holds fewer than the least, the best findings that qualify are suggested at once (top_up), whatever the hours watched and the weekly limit. Fewer than the least only when nothing else qualifies: a finding that does not is not worth mentioning.
- Among those that qualify, the kinds of finding the person usually acts on come first (see preferences.py).
"""

import json
import os
from datetime import datetime, timezone

from .config import Config
from .preferences import rank
from .store import Store, now
from .summary import watched_seconds

MIN_BUCKETS_FOR_SIGNATURE_FINDING = 2


class NotReady(Exception):
    pass


def _persistent(store: Store, signature_ids: list[str]) -> bool:
    if not signature_ids:
        return True  # telemetry-only findings rest on the summary's window comparison
    marks = ",".join("?" * len(signature_ids))
    buckets = store.db.execute(
        f"SELECT COUNT(DISTINCT bucket_start) FROM observations WHERE signature_id IN ({marks})", signature_ids
    ).fetchone()[0]
    return buckets >= MIN_BUCKETS_FOR_SIGNATURE_FINDING


def eligible_findings(store: Store, config: Config) -> list:
    ts = now()
    result = []
    for f in store.findings(("open", "later")):
        if f["status"] == "later" and (f["snoozed_until"] or 0) > ts:  # NOSONAR — a database row, read by column name
            continue
        if f["priority"] < config.min_priority:  # NOSONAR — a database row, read by column name
            continue
        if not _persistent(store, json.loads(f["signature_ids"])):  # NOSONAR — a database row, read by column name
            continue
        result.append(f)
    return result


def write_digest(store: Store, config: Config, out_dir: str, force: bool = False, learned: dict | None = None) -> str:
    ts = now()
    since = store.get_state("last_digest_ts", 0)
    watched_hours = watched_seconds(store, since, ts, config.poll_seconds) / 3600
    if watched_hours < config.min_watch_hours and not force:
        raise NotReady(
            f"Only {watched_hours:.1f}h watched since the last digest; {config.min_watch_hours}h needed (use --force to override)"
        )
    # Never more than max_to_review in To review; top-ups (which keep its least) do not count against the week
    week = store.db.execute("SELECT COUNT(*) FROM suggestions WHERE ts >= ? AND digest != ?", (ts - 7 * 86400, TOP_UP)).fetchone()[0]
    budget = min(config.digest_size, config.max_per_week - week, config.max_to_review - in_review(store))
    candidates = eligible_findings(store, config)
    if learned:
        candidates.sort(key=lambda f: rank(f, learned), reverse=True)
    chosen = candidates[: max(budget, 0)]

    stamp = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d-%H%M")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{stamp}.md")
    lines = [
        f"# Senti digest {stamp} UTC: `{config.name}` ({config.obp_base_url})",
        "",
        f"Watched for {watched_hours:.1f}h since the last digest. "
        f"{len(candidates)} finding(s) qualified; showing {len(chosen)}.",
        "",
    ]
    if not chosen:
        lines.append("**Nothing worth your attention right now.**")
        if config.max_to_review - in_review(store) <= 0:
            lines.append(f"\n(To review already holds {config.max_to_review}: deal with those first.)")
        elif budget <= 0:
            lines.append(f"\n(The weekly limit of {config.max_per_week} suggestions has been reached.)")
    for n, f in enumerate(chosen, 1):
        files = json.loads(f["files"])
        lines += [
            f"## {n}. {f['title']}",
            "",
            f"**{f['category']}** · priority {f['priority']} "
            f"(impact {f['impact']}/5, confidence {f['confidence']:.0%}, effort {f['effort']}/5, trend {f['trend']}) "
            f"· finding #{f['id']} `{f['key']}`",
            "",
            "**Evidence.** " + f["evidence"],
            "",
            "**Likely cause.** " + f["hypothesis"],
            "",
        ]
        if files:
            lines += ["**Where.** " + ", ".join(f"`{p}`" for p in files), ""]
        lines += [
            "**Suggested fix.** " + f["suggested_fix"],
            "",
            f"Respond with `uv run senti feedback {f['id']} relevant|important|urgent|acted|dismissed|later|fixed --comment \"...\"`",
            "",
        ]
    with open(path, "w") as fh:
        fh.write("\n".join(lines))
    for f in chosen:
        store.record_suggestion(f["id"], path, ts)
    store.set_state("last_digest_ts", ts)
    store.commit()
    top_up(store, config, learned)
    return path


UNDER_WAY = ("queued", "running", "ready", "staging", "staged")  # a fix under way: the finding is on Queued, Being fixed or To commit
TOP_UP = "top-up"  # what a suggestion made by top_up says instead of a digest's path
WAITING = f"(fix_status IS NULL OR fix_status NOT IN ({', '.join(repr(s) for s in UNDER_WAY)}))"


def in_review(store: Store) -> int:
    """How many findings To review holds: suggested, with no fix under way."""
    return store.db.execute(f"SELECT COUNT(*) FROM findings WHERE status = 'suggested' AND kind = 'finding' AND {WAITING}").fetchone()[0]


def top_up(store: Store, config: Config, learned: dict | None = None) -> list[int]:
    """Suggest the best findings that qualify for a digest, so that To review holds at least `min_to_review` while
    there are any: the kinds the person acts on first (with `learned`), else by priority. A finding the person has
    already responded to, or with a fix under way, is not suggested again. Returns the findings suggested."""
    need = config.min_to_review - in_review(store)
    if need <= 0:
        return []
    responded = {r[0] for r in store.db.execute("SELECT DISTINCT finding_id FROM feedback WHERE from_sentinel = 0")}
    under_way = {r[0] for r in store.db.execute(
        f"SELECT id FROM findings WHERE fix_status IN ({', '.join('?' * len(UNDER_WAY))})", UNDER_WAY)}
    worth = [f for f in eligible_findings(store, config)
             if f["status"] == "open" and f["id"] not in responded | under_way]
    score = (lambda f: rank(f, learned)) if learned else (lambda f: f["priority"])
    chosen = sorted(worth, key=score, reverse=True)[:need]
    ts = now()
    for f in chosen:
        store.record_suggestion(f["id"], TOP_UP, ts)
    store.commit()
    return [f["id"] for f in chosen]
