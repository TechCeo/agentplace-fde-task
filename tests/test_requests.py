"""The four required cases (success, incomplete data, repeated submission, unavailable service)
plus the edge cases that break integrations in production."""

from concurrent.futures import ThreadPoolExecutor

from tests.conftest import next_open_slot


# 1. Successful submission ---------------------------------------------------------------

def test_success_creates_exactly_one_record(env, good):
    r = env["client"].post("/requests", json=good, headers={"Idempotency-Key": "k-1"})
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["status"] == "created"
    assert data["request_id"].startswith("BRS-")
    assert len(env["upstream"].records) == 1
    rec = env["upstream"].records[data["request_id"]]["fields"]
    assert rec["Email"] == "ada@example.com"  # normalized
    assert rec["Phone"] == "+14155550100"
    assert rec["Service"] == "Plumbing repair visit"


def test_services_lists_exactly_five(env):
    assert len(env["client"].get("/services").json()["services"]) == 5


def test_requires_api_key(env, good):
    r = env["client"].post("/requests", json=good, headers={"X-API-Key": "wrong"})
    assert r.status_code == 401
    assert env["upstream"].calls == 0


# 2. Incomplete or invalid data ------------------------------------------------------------

def test_missing_fields_are_listed_and_nothing_is_sent(env, good):
    del good["email"]
    good["phone"] = "  "
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 422
    fields = {e["field"] for e in r.json()["errors"]}
    assert fields == {"email", "phone"}
    assert env["upstream"].calls == 0


def test_invalid_values_are_rejected(env, good):
    good.update(email="not-an-email", phone="12", preferred_time="tomorrow-ish")
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 422
    assert {e["field"] for e in r.json()["errors"]} == {"email", "phone", "preferred_time"}


def test_time_in_past_or_outside_hours_is_rejected(env, good):
    good["preferred_time"] = "2020-01-01T10:00:00-08:00"
    assert env["client"].post("/requests", json=good).status_code == 422
    good["preferred_time"] = next_open_slot(env["settings"]).replace("T10:00", "T22:00")
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 422 and "between" in r.json()["errors"][0]["message"]


def test_unknown_service_is_rejected_with_the_allowed_list(env, good):
    good["service_id"] = "roof-replacement"
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 422
    assert "plumbing-repair" in r.json()["errors"][0]["message"]


def test_non_json_body(env):
    r = env["client"].post("/requests", content=b"hello", headers={"Content-Type": "application/json"})
    assert r.status_code == 422


# 3. Repeated submission -------------------------------------------------------------------

def test_same_idempotency_key_returns_original(env, good):
    a = env["client"].post("/requests", json=good, headers={"Idempotency-Key": "k-1"})
    b = env["client"].post("/requests", json=good, headers={"Idempotency-Key": "k-1"})
    assert a.status_code == 201 and b.status_code == 200
    assert b.json()["status"] == "duplicate"
    assert a.json()["request_id"] == b.json()["request_id"]
    assert len(env["upstream"].records) == 1 and env["upstream"].calls == 1


def test_same_request_without_key_or_with_new_key_is_still_deduped(env, good):
    env["client"].post("/requests", json=good)
    variant = dict(good, email="ADA@example.com", phone="415 555 0100")  # same person, same slot
    r = env["client"].post("/requests", json=variant, headers={"Idempotency-Key": "a-new-key"})
    assert r.json()["status"] == "duplicate"
    assert len(env["upstream"].records) == 1


def test_key_reused_for_different_request_is_a_conflict(env, good):
    env["client"].post("/requests", json=good, headers={"Idempotency-Key": "k-1"})
    other = dict(good, service_id="deep-clean")
    r = env["client"].post("/requests", json=other, headers={"Idempotency-Key": "k-1"})
    assert r.status_code == 409
    assert len(env["upstream"].records) == 1


def test_concurrent_double_submit_creates_one_record(env, good):
    env["upstream"].delay_s = 0.2  # keep the first delivery in flight while the others arrive

    def send(_):
        return env["client"].post("/requests", json=good, headers={"Idempotency-Key": "k-race"}).json()["status"]

    with ThreadPoolExecutor(max_workers=10) as pool:
        statuses = list(pool.map(send, range(10)))
    assert statuses.count("created") == 1
    assert set(statuses) <= {"created", "duplicate", "pending"}
    assert len(env["upstream"].records) == 1 and env["upstream"].calls == 1


def test_lost_response_then_retry_does_not_duplicate_upstream(env, good):
    env["upstream"].lose_response_next = 1  # first write lands, but we see a timeout
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 201  # second attempt upserts the same record
    assert env["upstream"].calls == 2
    assert len(env["upstream"].records) == 1


# 4. Unavailable external service ----------------------------------------------------------

def test_transient_failure_is_retried_with_backoff(env, good):
    env["upstream"].fail_next = 2
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 201
    assert env["upstream"].calls == 3
    assert len(env["sleeps"]) == 2 and env["sleeps"][1] > env["sleeps"][0] * 0.5


def test_down_mode_returns_503_queued_and_never_claims_success(env, good):
    env["client"].post("/admin/down-mode", params={"enabled": True})
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "60"
    data = r.json()
    assert data["status"] == "queued"
    assert "NOT yet confirmed" in data["message_for_customer"]
    assert env["upstream"].records == {}
    assert env["client"].get(f"/requests/{data['request_id']}").json()["status"] == "queued"


def test_queued_request_is_delivered_once_service_recovers(env, good):
    env["client"].post("/admin/down-mode", params={"enabled": True})
    rid = env["client"].post("/requests", json=good).json()["request_id"]
    env["client"].post("/admin/down-mode", params={"enabled": False})
    assert env["client"].post("/admin/flush-queue").json()["results"] == {rid: "created"}
    # A late customer retry after recovery is a duplicate, not a second record.
    assert env["client"].post("/requests", json=good).json()["status"] == "duplicate"
    assert len(env["upstream"].records) == 1


def test_customer_retry_while_queued_redelivers_when_back_up(env, good):
    env["client"].post("/admin/down-mode", params={"enabled": True})
    env["client"].post("/requests", json=good)
    env["client"].post("/admin/down-mode", params={"enabled": False})
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 201 and r.json()["status"] == "created"
    assert len(env["upstream"].records) == 1


def test_store_claim_is_atomic_across_threads(tmp_path, good, env):
    """Hit the SQLite ledger directly from 20 threads, half with no key: exactly one claim wins."""
    from app.models import validate_payload
    from app.store import Store

    store = Store(str(tmp_path / "race.db"))
    req = validate_payload(good, env["settings"])
    with ThreadPoolExecutor(max_workers=20) as pool:
        wins = list(pool.map(lambda i: store.claim(req, "k" if i % 2 else None, {"i": i})[1], range(20)))
    assert wins.count(True) == 1


def test_upstream_records_endpoint_reads_real_upstream_even_in_down_mode(env, good):
    env["client"].post("/requests", json=good)
    env["client"].post("/admin/down-mode", params={"enabled": True})
    r = env["client"].get("/admin/upstream-records", params={"field": "Email", "value": "ada@example.com"})
    assert r.status_code == 200 and r.json()["count"] == 1
    assert env["client"].get("/admin/upstream-records", params={"field": "Name", "value": "x"}).status_code == 422


def test_non_text_values_are_rejected_not_stringified(env, good):
    """Found by the live e2e run: name=12345 was accepted because the code called str() on it."""
    for field, value in [("name", 12345), ("phone", 4155550100), ("service_id", ["deep-clean"]),
                         ("email", {"a": "b"}), ("preferred_time", 1765000000), ("notes", 0)]:
        r = env["client"].post("/requests", json={**good, field: value})
        assert r.status_code == 422, (field, r.text)
        assert [e["field"] for e in r.json()["errors"]] == [field], (field, r.json())
    assert env["upstream"].calls == 0 and not env["upstream"].records


def test_resubmit_after_ledger_loss_is_an_honest_duplicate(env, good, tmp_path):
    """Render's free disk is ephemeral: a restart wipes the ledger but not Airtable.

    The resubmission must say 'duplicate' with the original reference, not 'created' again,
    and must not touch the existing record.
    """
    from app.main import create_app
    from app.store import Store
    from fastapi.testclient import TestClient

    first = env["client"].post("/requests", json=good).json()
    calls_before = env["upstream"].calls
    fresh = create_app(env["settings"], upstream=env["upstream"], store=Store(str(tmp_path / "wiped.db")),
                       sleep=lambda s: None)
    r = TestClient(fresh, headers={"X-API-Key": "test-key"}).post("/requests", json=good)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "duplicate" and r.json()["request_id"] == first["request_id"]
    assert env["upstream"].calls == calls_before  # no second write
    assert len(env["upstream"].records) == 1


def test_lookup_failure_falls_back_to_normal_delivery(env, good):
    """If the pre-write lookup itself fails, we still queue honestly rather than erroring."""
    env["client"].post("/admin/down-mode", params={"enabled": True})
    r = env["client"].post("/requests", json=good)
    assert r.status_code == 503 and r.json()["status"] == "queued"
    assert not env["upstream"].records


def test_invisible_and_control_characters_are_rejected(env, good):
    """NUL, newlines and bidi overrides in a name are invisible to staff and corrupt records."""
    for field, value in [("name", "Ada\u0000Lovelace"), ("name", "Ada\nLovelace"),
                         ("name", "Ada‮ecalevol"), ("phone", "+1 415​555 0100"),
                         ("notes", "gate code\u0000 1234")]:
        r = env["client"].post("/requests", json={**good, field: value})
        assert r.status_code == 422, (field, value, r.text)
        assert r.json()["errors"][0]["field"] == field
    assert not env["upstream"].records


def test_notes_keep_newlines_and_names_keep_emoji(env, good):
    good.update(name="Ada 👩‍🔧", notes="Gate code 1234\nDog is friendly\tthanks")
    assert env["client"].post("/requests", json=good).status_code == 201


def test_phone_digits_from_any_script_are_stored_as_ascii(env, good):
    for i, phone in enumerate(["+١ ٤١٥ ٥٥٥ ٠١٠٠", "+１ ４１５ ５５５ ０１００"]):
        r = env["client"].post("/requests", json={**good, "email": f"p{i}@example.com", "phone": phone})
        assert r.status_code == 201, r.text
        assert env["upstream"].records[r.json()["request_id"]]["fields"]["Phone"] == "+14155550100"


def test_oversized_or_deeply_nested_body_is_refused_cleanly(env):
    r = env["client"].post("/requests", content=b'{"notes":"' + b"x" * 70_000 + b'"}',
                           headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["errors"][0]["field"] == "body"
    # 50 KB of '[' is under the size cap but deep enough to overflow the JSON parser's recursion.
    r = env["client"].post("/requests", content=b"[" * 25_000 + b"]" * 25_000,
                           headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and r.json()["status"] == "invalid"


def test_purge_removes_only_example_com_records_and_their_ledger_rows(env, good):
    test_rid = env["client"].post("/requests", json=good).json()["request_id"]  # Ada@Example.com
    real = {**good, "email": "ada@brightside-customer.org"}
    real_rid = env["client"].post("/requests", json=real).json()["request_id"]
    assert env["client"].post("/admin/purge-test-records", headers={"X-API-Key": "wrong"}).status_code == 401
    r = env["client"].post("/admin/purge-test-records").json()
    assert r == {"deleted": 1, "request_ids": [test_rid]}
    assert list(env["upstream"].records) == [real_rid]
    assert env["client"].get(f"/requests/{test_rid}").status_code == 404
    # The same test request can run again from a clean slate.
    assert env["client"].post("/requests", json=good).status_code == 201
