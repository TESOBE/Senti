"""Masking the log lines Senti keeps, before they are stored, so what could identify a person or let someone in never
reaches the database, the page or an AI run.

A masked value is replaced by its kind and a short keyed hash, as <email#3f9a2c1b>. The same value has the same hash
in every line and every instance, so a pattern still shows (the same user failing again and again, one token used from
two places), but the value cannot be read back. The hash is keyed with a secret of this Senti's (sentinel-mask.key in
Senti's folder), so a short value such as an account number cannot be found by hashing every possible one.

The key is replaced every KEY_DAYS days, and the old one is thrown away, so a key that leaks exposes only the lines
masked with it, and once it is gone nobody can find what its hashes stand for. A value masked before and after the
change has two different hashes, so a pattern that spans the day of the change is not seen.

What it cannot catch: a person's name, an address or other free text a service writes into a line. Quoted values are
kept, because they are mostly what makes a line useful (a bank id, a field name, an error message).
"""

import fcntl
import hashlib
import hmac
import os
import re
import secrets
import time

from .home import in_home

KEY_FILE = "sentinel-mask.key"
HASH_LENGTH = 8  # hex characters: enough to tell values apart in a few samples
KEY_DAYS = 30  # how long a key is used before it is replaced
CHECK_SECONDS = 300  # how often a process looks whether another one has replaced the key

# Names whose value is a secret wherever it is written as name=value, name: value or "name": "value"
SECRET_NAMES = (r"username|user_name|password|passwd|pwd|passphrase|secret|client_secret|consumer_secret|token|access_token|refresh_token|"
                r"id_token|api_key|apikey|consumer_key|private_key|authorization|cookie|set-cookie|sessionid|"
                r"jsessionid|otp|pin|cvv|cvc|signature")

# Order matters: the specific shapes go before the general ones, and a value already masked is not masked again.
RULES: list[tuple[str, re.Pattern]] = [
    ("jwt", re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*")),
    ("token", re.compile(r"(?i)(?<=\bBearer )[\w.~+/=-]+|(?<=\bBasic )[\w.~+/=-]+")),
    ("secret", re.compile(rf"(?i)(?<![\w-])[\"']?(?:{SECRET_NAMES})[\"']?\s*[:=]\s*(?!<)(?!(?:Bearer|Basic)\b)"
                          r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&}\]\)]+)")),
    ("email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")),
    ("uuid", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
    ("ip", re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")),
    ("card", re.compile(r"\b\d{4}(?:[ -]?\d{4}){2}[ -]?\d{1,7}\b")),
    ("hex", re.compile(r"\b[0-9a-fA-F]{16,}\b")),
    ("token", re.compile(r"\b[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]{18,}\b")),
    ("number", re.compile(r"(?<![\w.:#-])\d{8,}(?![\w.:-])")),
]
MASKED = re.compile(r"<[a-z]+#[0-9a-f]{%d}>" % HASH_LENGTH)

_keys: dict[str, tuple[bytes, float]] = {}  # the key read from each path, and when it was read


def _write_new_key(path: str) -> None:
    """A new key in place of the old one, readable only by the user Senti runs as. Written beside it and then moved
    over it, so no process ever reads half a key."""
    new = path + ".new"
    if os.path.exists(new):
        os.remove(new)  # left by a process that stopped while writing
    descriptor = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as f:
        f.write(secrets.token_hex(32))
    os.replace(new, path)


def _key() -> bytes:
    """This Senti's masking key: made the first time it is needed and replaced when it is KEY_DAYS old. Every Senti
    process shares it; a lock makes sure only one of them replaces it, and the others take the new one within
    CHECK_SECONDS."""
    path = in_home(KEY_FILE)
    kept = _keys.get(path)
    if kept and time.time() - kept[1] < CHECK_SECONDS:
        return kept[0]
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not os.path.exists(path) or time.time() - os.path.getmtime(path) >= KEY_DAYS * 86400:
            _write_new_key(path)
        with open(path) as f:
            key = bytes.fromhex(f.read().strip())
    _keys[path] = (key, time.time())
    return key


def _hash(value: str) -> str:
    return hmac.new(_key(), value.encode(), hashlib.sha256).hexdigest()[:HASH_LENGTH]


def mask(text: str) -> str:
    """`text` with each value the rules know replaced by <kind#hash>."""
    for kind, rule in RULES:
        def replace(match: re.Match, kind=kind) -> str:
            whole = match.group(0)
            if match.groups() and match.group(1) is not None:  # name=value: only the value is masked
                value, before = match.group(1), whole[: match.start(1) - match.start(0)]
            else:
                value, before = whole, ""
            return whole if MASKED.fullmatch(value) else f"{before}<{kind}#{_hash(value)}>"
        text = rule.sub(replace, text)
    return text


EXPLAINED = ("Values that could identify a person or let someone in (email addresses, ids, IP addresses, tokens, "
             "secrets, account and card numbers) are masked as <kind#hash>: the same value has the same hash in every "
             "line, so you can tell whether two lines are about the same user or token, but not what the value was.")
