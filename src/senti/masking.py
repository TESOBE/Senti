"""Masking the log lines Senti keeps, before they are stored, so what could identify a person or let someone in never
reaches the database, the page or an AI run.

A masked value is replaced by its kind and a short keyed hash, as <email#3f9a2c1b>. The same value has the same hash
in every line and every instance, so a pattern still shows (the same user failing again and again, one token used from
two places), but the value cannot be read back. The hash is keyed with a secret made once for this Senti
(sentinel-mask.key in Senti's folder), so a short value such as an account number cannot be found by hashing every
possible one.

What it cannot catch: a person's name, an address or other free text a service writes into a line. Quoted values are
kept, because they are mostly what makes a line useful (a bank id, a field name, an error message).
"""

import hashlib
import hmac
import os
import re
import secrets

from .home import in_home

KEY_FILE = "sentinel-mask.key"
HASH_LENGTH = 8  # hex characters: enough to tell values apart in a few samples

# Names whose value is a secret wherever it is written as name=value, name: value or "name": "value"
SECRET_NAMES = (r"password|passwd|pwd|passphrase|secret|client_secret|consumer_secret|token|access_token|refresh_token|"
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

_keys: dict[str, bytes] = {}


def _key() -> bytes:
    """This Senti's masking secret, made the first time it is needed. Readable only by the user Senti runs as."""
    path = in_home(KEY_FILE)
    if path not in _keys:
        if not os.path.exists(path):
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as f:
                f.write(secrets.token_hex(32))
        with open(path) as f:
            _keys[path] = bytes.fromhex(f.read().strip())
    return _keys[path]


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
