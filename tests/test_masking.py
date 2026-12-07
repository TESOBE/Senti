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
    for secret in ("alice@example.com", "10.1.2.3", "abc.def-ghi", "hunter2", "s3cr3t", "0f8fac5e", "WEST 1234",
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
