"""How much each part of a finding counts towards its priority (the Settings page's sliders).

A finding's priority is its impact times Senti's confidence in it, divided by the effort to fix it, times the
weight of its trend (for a finding from log messages only), times the weight of how easy an attack using it is
to attempt, a weight when only obscurity protects it, and a weight when it is within the service's focus
(`store.priority_of`). Impact, confidence and effort are raised to a power: 1 counts the part as it
is, 0 leaves it out, and 2 makes it count twice over. The defaults (`store.DEFAULT_WEIGHTS`) give the priority Senti
has always worked out.

The weights hold for every service. They are kept in the database of every instance, so a process that opens one
reads them there, and the newest saved wins when they differ. Saving new weights works out the priority of every
finding again, which changes the order findings are shown and fixed in, and which reach the digest
(SENTINEL_MIN_PRIORITY). The category weights Senti learns from your responses (preferences.py) still apply on top.
"""

import json

from .config import Config
from .store import DEFAULT_WEIGHTS, SCORING, Store, now

# Each weight: what the slider is called, what it says, and its lowest and highest value
SLIDERS = {
    "impact": ("Impact", "How much the harm a problem does counts. At 0 a small problem comes as soon as a large one.", 0, 3),
    "confidence": ("Confidence", "How much Senti's certainty that the problem is real counts. At 0 a guess comes as soon as a sure thing.", 0, 3),
    "effort": ("Effort", "How much the work to fix a problem holds it back. At 0 a large fix comes as soon as a small one.", 0, 3),
    "trend_new": ("New problems", "The weight of a problem in the logs that Senti has only just started to see. Trend counts only for problems seen in log messages, not for those found in the code or by a scanner.", 0.1, 3),
    "trend_rising": ("Rising problems", "The weight of a problem in the logs that Senti sees more often than before.", 0.1, 3),
    "trend_stable": ("Steady problems", "The weight of a problem in the logs that Senti sees about as often as before.", 0.1, 3),
    "trend_falling": ("Falling problems", "The weight of a problem in the logs that Senti sees less often than before.", 0.1, 3),
    "ease_very_easy": ("Very easy to attempt", "The weight of a problem anyone can try to use, without even logging in.", 0.1, 3),
    "ease_easy": ("Easy to attempt", "The weight of a problem anyone with an ordinary login can try to use, with no Role or special right. On most services anyone can sign up, so this is nearly as open as no login.", 0.1, 3),
    "ease_harder": ("Harder to attempt", "The weight of a problem that only someone holding a Role, or another right ordinary users are not given, can try to use.", 0.1, 3),
    "ease_hard": ("Hard to attempt", "The weight of a problem that needs administrator rights, access inside your network or to the machine, an unusual configuration or a narrow race.", 0.05, 3),
    "obscurity_only": ("Protected only by obscurity", "The weight of a problem where the only thing in the way is an id or address the attacker is never shown. To the left, Senti leaves these problems until later. At 1 it treats them like any other problem: slide it there if you think such ids leak.", 0.05, 1),
    "in_focus": ("In focus", "The weight of a problem within what you asked Senti to focus on for its service. Above 1, such problems come sooner.", 1, 3),
}


def get(configs: list[Config]) -> dict:
    """The weights, as last saved on any instance, else the defaults."""
    saved = []
    for c in configs:
        store = Store(c.db_path)
        try:
            if value := store.get_state(SCORING):
                saved.append(value)
        finally:
            store.close()
    newest = max(saved, key=lambda value: value["saved_at"])["weights"] if saved else {}
    return {key: newest.get(key, default) for key, default in DEFAULT_WEIGHTS.items()}


def checked(weights) -> dict:
    """The weights sent, each a number within its slider's range; every one must be sent."""
    if not isinstance(weights, dict) or set(weights) != set(SLIDERS):
        raise ValueError(f"Send a value for each of these weights: {', '.join(SLIDERS)}.")
    result = {}
    for key, (name, _, lowest, highest) in SLIDERS.items():
        value = weights[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not lowest <= value <= highest:
            raise ValueError(f"The weight for {name} must be a number from {lowest} to {highest}.")
        result[key] = round(float(value), 2)
    return result


def save(configs: list[Config], weights) -> dict:
    """Keep the weights on every instance and work out every finding's priority again with them."""
    weights = checked(weights)
    saved_at = now()
    for c in configs:
        store = Store(c.db_path)
        try:
            store.set_weights(weights, saved_at)
            store.commit()
        finally:
            store.close()
    return weights


def examples(configs: list[Config], limit: int = 12) -> list[dict]:
    """The open findings with the highest priority, across every instance, with what their priority is made of, so
    the page can show how the order changes as a slider moves."""
    found = []
    for c in configs:
        store = Store(c.db_path)
        try:
            rows = store.db.execute(
                "SELECT id, title, impact, confidence, effort, trend, signature_ids, easy_to_attempt, obscurity_only, "
                "in_focus, priority FROM findings WHERE kind = 'finding' AND status NOT IN ('dismissed', 'fixed', 'acted') "
                "ORDER BY priority DESC LIMIT ?", (limit,)).fetchall()
            found += [{**{k: r[k] for k in r.keys() if k != "signature_ids"},
                       "from_logs": bool(json.loads(r["signature_ids"] or "[]")), "obscurity_only": bool(r["obscurity_only"]),
                       "in_focus": bool(r["in_focus"]), "instance": c.name, "service": c.service}
                      for r in rows]
        finally:
            store.close()
    return sorted(found, key=lambda f: f["priority"], reverse=True)[:limit]


def page_data(configs: list[Config]) -> dict:
    return {"weights": get(configs), "defaults": DEFAULT_WEIGHTS,
            "sliders": [{"key": key, "name": name, "says": says, "lowest": lowest, "highest": highest}
                        for key, (name, says, lowest, highest) in SLIDERS.items()],
            "examples": examples(configs)}
