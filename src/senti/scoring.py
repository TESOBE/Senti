"""How much each part of a finding counts towards its priority (the Settings page's sliders).

A finding's priority is its impact times Senti's confidence in it, divided by the effort to fix it, times the
weight of its trend, times a weight when the problem is hard to reach, and a weight when it is within the
service's focus (`store.priority_of`). Impact, confidence and effort are raised to a power: 1 counts the part as it
is, 0 leaves it out, and 2 makes it count twice over. The defaults (`store.DEFAULT_WEIGHTS`) give the priority Senti
has always worked out.

The weights hold for every service. They are kept in the database of every instance, so a process that opens one
reads them there, and the newest saved wins when they differ. Saving new weights works out the priority of every
finding again, which changes the order findings are shown and fixed in, and which reach the digest
(SENTINEL_MIN_PRIORITY). The category weights Senti learns from your responses (preferences.py) still apply on top.
"""

from .config import Config
from .store import DEFAULT_WEIGHTS, SCORING, Store, now

# Each weight: what the slider is called, what it says, and its lowest and highest value
SLIDERS = {
    "impact": ("Impact", "How much the harm a problem does counts. At 0 a small problem comes as soon as a large one.", 0, 3),
    "confidence": ("Confidence", "How much Senti's certainty that the problem is real counts. At 0 a guess comes as soon as a sure thing.", 0, 3),
    "effort": ("Effort", "How much the work to fix a problem holds it back. At 0 a large fix comes as soon as a small one.", 0, 3),
    "trend_new": ("New problems", "The weight of a problem Senti has only just started to see.", 0.1, 3),
    "trend_rising": ("Rising problems", "The weight of a problem Senti sees more often than before.", 0.1, 3),
    "trend_stable": ("Steady problems", "The weight of a problem Senti sees about as often as before.", 0.1, 3),
    "trend_falling": ("Falling problems", "The weight of a problem Senti sees less often than before.", 0.1, 3),
    "hard_to_reach": ("Hard to reach", "Some problems can only be used by an attacker who has something they are unlikely to have, such as another person's id that is never shown to them, an administrator's rights or access to your internal network. To the left, Senti leaves these problems until later. At the far right, it treats them like any other problem. For example, if you fear user ids have been leaked, slide this to the right: a problem that needs someone's id is no longer hard to reach.", 0.05, 1),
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
                "SELECT id, title, impact, confidence, effort, trend, hard_to_reach, in_focus, priority FROM findings "
                "WHERE kind = 'finding' AND status NOT IN ('dismissed', 'fixed', 'acted') "
                "ORDER BY priority DESC LIMIT ?", (limit,)).fetchall()
            found += [{**dict(r), "hard_to_reach": bool(r["hard_to_reach"]), "in_focus": bool(r["in_focus"]), "instance": c.name}
                      for r in rows]
        finally:
            store.close()
    return sorted(found, key=lambda f: f["priority"], reverse=True)[:limit]


def page_data(configs: list[Config]) -> dict:
    return {"weights": get(configs), "defaults": DEFAULT_WEIGHTS,
            "sliders": [{"key": key, "name": name, "says": says, "lowest": lowest, "highest": highest}
                        for key, (name, says, lowest, highest) in SLIDERS.items()],
            "examples": examples(configs)}
