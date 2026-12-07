import os
import stat

from senti import masking
from senti.masking import mask
from senti.store import Store


def kinds(text: str) -> list[str]:
    return [m.group(0).split("#")[0][1:] for m in masking.MASKED.finditer(text)]


def test_what_could_identify_a_person_or_let_someone_in_is_masked(senti_home):
    line = ("User alice@example.com from 10.1.2.3 failed: Authorization: Bearer abc.def-ghi password=hunter2 "
            "\"client_secret\": \"s3cr3t\" consent 0f8fac5e-0e1a-4cd5-9a5b-3c1e2d4f5a6b iban GB82 WEST 1234 5698 7654 32 "
            "card 4111 1111 1111 1111 account 123456789012 jwt eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl")
    masked = mask(line)
    for secret in ("alice@example.com", "10.1.2.3", "abc.def-ghi", "hunter2", "henry", "s3cr3t", "0f8fac5e", "WEST 1234",
                   "4111", "123456789012", "eyJhbGciOi"):
        assert secret not in masked, secret
    assert "password=<secret#" in masked and '"client_secret": <secret#' in masked and "Bearer <token#" in masked
    assert set(kinds(masked)) >= {"email", "ip", "token", "secret", "uuid", "iban", "card", "number", "jwt"}


def test_the_same_value_has_the_same_hash_and_what_makes_a_line_useful_is_kept(senti_home):
    one, two = mask("Bank 'gh.29.uk' not found for bob@example.com (500 after 120 ms)"), mask("again bob@example.com")
    assert "'gh.29.uk'" in one and "500 after 120 ms" in one
    assert one.split("for ")[1].split(" ")[0] == two.split("again ")[1]
    assert mask("carol@example.com") != mask("bob@example.com")
    assert mask(one) == one  # masking twice changes nothing


def test_the_key_is_made_once_and_only_its_owner_can_read_it(senti_home):
    first = mask("dave@example.com")
    path = senti_home / masking.KEY_FILE
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    masking._keys.clear()
    assert mask("dave@example.com") == first


def test_samples_stored_unmasked_are_masked_when_the_database_is_next_opened(senti_home):
    path = str(senti_home / "sentinel.db")
    store = Store(path)
    store.db.execute("INSERT INTO signatures (id, level, logger, exception, endpoint, template, first_seen, last_seen, total_count) "
                     "VALUES ('s', 'ERROR', '', '', '', 't', 1, 1, 1)")
    store.db.execute("INSERT INTO samples (signature_id, ts, message) VALUES ('s', 1, 'old line for erin@example.com')")
    store.set_state("samples_masked_upto", 0)
    store.commit()
    store.close()
    store = Store(path)
    [old] = [r["message"] for r in store.db.execute("SELECT message FROM samples")]
    assert "erin@example.com" not in old and "<email#" in old
    store.db.execute("INSERT INTO samples (signature_id, ts, message) VALUES ('s', 2, 'kept by older code for frank@example.com')")
    store.commit()
    store.close()
    store = Store(path)
    assert all("@example.com" not in r["message"] for r in store.db.execute("SELECT message FROM samples"))
    store.close()


def test_every_claude_run_is_denied_senti_s_secrets(senti_home, monkeypatch):
    from senti import analyst
    seen = {}

    class Stop(Exception):
        pass

    def popen(cmd, **kwargs):
        seen["cmd"] = cmd
        raise Stop

    monkeypatch.setattr(analyst.subprocess, "Popen", popen)
    try:
        analyst.run_claude(["claude", "-p", "hello"], {}, 1, lambda kind, text: None, analyst.threading.Event())
    except Stop:
        pass
    cmd = seen["cmd"]
    denied = cmd[cmd.index("--disallowedTools") + 1: cmd.index("-p")]
    assert f"Read(/{senti_home}/{masking.KEY_FILE}*)" in denied and f"Read(/{senti_home}/.env*)" in denied
    assert f"Edit(/{senti_home}/{masking.KEY_FILE}*)" in denied


def test_the_key_is_replaced_when_it_is_30_days_old_and_the_old_one_is_gone(senti_home, monkeypatch):
    first = mask("grace@example.com")
    path = senti_home / masking.KEY_FILE
    old_key = path.read_text()
    masking._keys.clear()
    days_ago = __import__("time").time() - 29 * 86400
    os.utime(path, (days_ago, days_ago))
    assert mask("grace@example.com") == first  # 29 days: the same key
    masking._keys.clear()
    days_ago -= 86400
    os.utime(path, (days_ago, days_ago))
    assert mask("grace@example.com") != first  # 30 days: a new key
    assert path.read_text() != old_key and stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not (senti_home / (masking.KEY_FILE + ".new")).exists()


def test_the_latest_lines_are_kept_spread_out_and_old_ones_go(senti_home):
    from senti import store as store_module
    from senti.store import Store
    store = Store(str(senti_home / "sentinel.db"))
    sig = type("Sig", (), {"id": "s", "level": "ERROR", "logger": "", "exception": "", "endpoint": "", "template": "t"})()
    spacing = store_module.SAMPLE_SPACING_SECONDS
    for n in range(8):
        store.record_occurrence(sig, 1000 + n * spacing, 0, f"line {n}")
    store.record_occurrence(sig, 1000 + 7 * spacing + 1, 0, "a burst right after")
    kept = [r["message"] for r in store.db.execute("SELECT message FROM samples ORDER BY ts")]
    assert kept == ["line 3", "line 4", "line 5", "line 6", "line 7"]
    store.prune(1)  # every line is older than a day
    assert store.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0
    store.close()
