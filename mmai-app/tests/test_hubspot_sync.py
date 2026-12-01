"""HubSpot contact sync (1 Dec 2026): ad-tracked enquiries are written to HubSpot contacts through an outbox and a worker, under the
client's five rules (see server/hubspot.py). OFF by default.

Offline only. The HTTP layer is a scripted stand-in for api.hubapi.com (FakeHubSpot, injected as `http=`), and an autouse fixture makes
any real socket connection fail the test, so nothing here can reach HubSpot or anything else. Temp SQLite per test (or the disposable
PostgreSQL database when MMAI_TEST_DATABASE_URL is set, like the rest of the suite). Both public paths run through the real routes:
MateBot (`enquiries`) and HomeBot (`homebot_enquiries`).
"""
import ast
import json
import logging
import re
import shutil
import socket
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from urllib import error as urlerror
from urllib.parse import urlsplit

import pytest

from server import homebot, hubspot, notifications, seed
from server.db import now_iso, row, rows, transaction
from server.enquiries import create_enquiry, purge_expired
from tests.test_data_and_api import good_answers
from tests.test_homebot import body as hb_body, client  # noqa: F401  (client is the fixture)

APP = Path(__file__).resolve().parents[1]                       # mmai-app
TOKEN = "hs-test-token-0123abcd-SECRET-never-in-a-log-a-row-or-an-error"
EMAIL = "ad.visitor@example.com"
EMAIL_TYPED = "Ad.Visitor@Example.COM"                          # the form lower-cases it; HubSpot is searched with the lower-case form
# A realistic click id: about 90 characters, upper and lower case, digits, '-' and '_' (it must reach HubSpot exactly as saved).
GCLID = "Cj0KCQjwr4OwBhCbARIsAEcnnSxQ8mZ_kT1-hVdWuYpL3nBfRjO9sGcEaXyHiKzUwN7tAqMvPlD2eCbFgJoIrS0"
TRACKING = {
    "gclid": GCLID,
    "gbraid": "0AAAAAoJ_Qk-gBraidExample123",
    "wbraid": "CjkKCwiA_JWkBhCHARIoAK3zOVfy2b-wbraidExample",
    "utm_campaign": "AU_Search_Melbourne_Student_Apartments",
    "utm_ad_group": "Furnished-Apartments-CBD",
    "utm_keyword": "Furnished Apartment Melbourne CBD",
}
EXPECTED = {"hs_google_click_id": GCLID, "search_term": TRACKING["utm_keyword"], "campaign": TRACKING["utm_campaign"],
            "ad_group": TRACKING["utm_ad_group"]}              # what HubSpot must receive for TRACKING (gbraid / wbraid are never sent)
TRACKING_NAMES = set(EXPECTED)
ZERO = {"sent": 0, "retry": 0, "failed": 0, "held": 0, "skipped": 0}


def MK(n):
    return f"hs-mate-key-{n:04d}-" + "m" * 16                   # submission keys are 16-128 characters


def HK(n):
    return f"hs-home-key-{n:04d}"


# ----------------------------------------------------------------------------------------------------------------- helpers
def _post(c, path, payload, key):
    return c.anon.post(path, json=payload, headers={"X-Submission-Key": key})


def mate(c, tracking=None, *, test=False, key=None, email=EMAIL_TYPED, **over):
    a = good_answers(is_test=test, email=email, **over)
    if tracking is not None:
        a["tracking"] = tracking
    return _post(c, "/api/public/enquiries", a, key or MK(1))


def home(c, tracking=None, *, test=False, key=None, email=EMAIL_TYPED, **over):
    b = hb_body(is_test=test, email=email, **over)
    if tracking is not None:
        b["tracking"] = tracking
    return _post(c, "/api/public/homebot/enquiries", b, key or HK(1))


SENDERS = {"matebot": (mate, "enquiries"), "homebot": (home, "homebot_enquiries")}
BOTS = pytest.mark.parametrize("bot", ["matebot", "homebot"])


def outbox(c):
    return rows(c.db.execute("SELECT * FROM hubspot_outbox ORDER BY id"))


def one(c):
    found = outbox(c)
    assert len(found) == 1, found
    return found[0]


def run(c, http, **kw):
    """One worker pass over the database with the scripted HubSpot."""
    return hubspot.deliver_pending(c.db, http=http, **kw)


def later(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(microsecond=0).isoformat()


def _resp(status=200, body=None, headers=None):
    raw = body if isinstance(body, bytes) else json.dumps({} if body is None else body).encode("utf-8")
    return status, dict(headers or {}), raw


class FakeHubSpot:
    """Scripted stand-in for api.hubapi.com. It keeps contacts, answers search / create / update the way HubSpot does (email is unique,
    creating an existing email is a 409), records every request, and lets a test queue a specific answer, failure or callable for the
    next request of one step. Used as `http=`: it is called as http(method, url, data, headers, timeout)."""

    def __init__(self):
        self.contacts = {}                                      # id -> properties
        self.calls = []                                         # every request, in order
        self.script = {"search": [], "create": [], "update": []}   # queued answers: a (status, headers, body) tuple, an exception, or a callable
        self._next = 5000

    def add(self, email, **props):
        self._next += 1
        self.contacts[str(self._next)] = {"email": email, **props}
        return str(self._next)

    def ops(self):
        return [c["op"] for c in self.calls]

    def __call__(self, method, url, data, headers, timeout):
        path = urlsplit(url).path
        op = "search" if path.endswith("/search") else ("create" if method == "POST" else "update")
        payload = json.loads(data.decode("utf-8")) if data else None
        self.calls.append({"op": op, "method": method, "url": url, "path": path, "body": payload, "raw": data,
                           "headers": dict(headers), "timeout": timeout})
        if self.script[op]:
            step = self.script[op].pop(0)
            if isinstance(step, BaseException):
                raise step
            if callable(step):
                return step(self, payload, path)
            return step
        return getattr(self, "_" + op)(payload, path)

    def _search(self, payload, path):
        email = payload["filterGroups"][0]["filters"][0]["value"]
        hits = [cid for cid, p in self.contacts.items() if p.get("email") == email][: payload["limit"]]
        return _resp(200, {"total": len(hits), "results": [{"id": cid, "properties": {"email": email}} for cid in hits]})

    def _create(self, payload, path):
        props = payload["properties"]
        if any(p.get("email") == props.get("email") for p in self.contacts.values()):
            return _resp(409, {"status": "error", "message": "Contact already exists. Existing ID: 1", "category": "CONFLICT"})
        self._next += 1
        self.contacts[str(self._next)] = dict(props)
        return _resp(201, {"id": str(self._next), "properties": dict(props)})

    def _update(self, payload, path):
        cid = path.rsplit("/", 1)[1]
        if cid not in self.contacts:
            return _resp(404, {"status": "error", "message": "resource not found", "category": "OBJECT_NOT_FOUND"})
        self.contacts[cid].update(payload["properties"])
        return _resp(200, {"id": cid, "properties": dict(self.contacts[cid])})


def assert_client_rules(fake):
    """The client's rules, checked on every request a test made: only the allowed names, nothing empty, nothing lifecycle, tracking-only
    updates, the one fixed host, and the bearer token present."""
    for call in fake.calls:
        assert call["url"].startswith("https://api.hubapi.com/") and call["headers"]["Authorization"] == "Bearer " + TOKEN
        raw = call["raw"].decode("utf-8").lower()
        assert "lifecycle" not in raw and "lead_status" not in raw and "leadstatus" not in raw
        if call["op"] == "search":
            continue
        props = call["body"]["properties"]
        assert set(props) <= hubspot.ALLOWED_PROPERTIES
        assert all(isinstance(v, str) and v.strip() for v in props.values())
        if call["op"] == "update":
            assert call["method"] == "PATCH" and set(props) <= TRACKING_NAMES
        else:
            assert call["method"] == "POST"


# ---------------------------------------------------------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Nothing in this file may open a connection to anything. (The ASGI test client and SQLite use no sockets.)"""
    def refuse(*a, **k):
        raise AssertionError("a test tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture(autouse=True)
def _hubspot_defaults(monkeypatch):
    """Every test starts from the shipped defaults: switch off, no token, no TEST sync, no pause left over from another test."""
    for name in ("MMAI_HUBSPOT", "MMAI_HUBSPOT_SYNC_TEST", "HUBSPOT_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hubspot, "_auth_pause_until", 0.0)
    monkeypatch.setattr(hubspot, "_warned", {})


@pytest.fixture
def on(monkeypatch):
    """HubSpot switched on with a token: what a deployment that has enabled the sync looks like."""
    monkeypatch.setenv("MMAI_HUBSPOT", "1")
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", TOKEN)


# ============================================================================================== which enquiries get a row
@BOTS
def test_an_ad_tracked_real_enquiry_queues_exactly_one_sync_row(client, on, bot):
    send, _ = SENDERS[bot]
    r = send(client, TRACKING)
    assert r.status_code == 201, r.text
    o = one(client)
    assert (o["source"], o["enquiry_id"], o["status"], o["attempts"]) == (bot, r.json()["id"], "queued", 0)
    assert o["last_error"] is None and o["hubspot_contact_id"] is None and o["action"] is None and o["note"] is None


@BOTS
@pytest.mark.parametrize("key", ["gclid", "utm_campaign", "utm_ad_group", "utm_keyword"])
def test_any_one_of_the_four_values_is_enough(client, on, bot, key):
    send, _ = SENDERS[bot]
    assert send(client, {key: TRACKING[key]}).status_code == 201
    assert one(client)["status"] == "queued"


@BOTS
@pytest.mark.parametrize("tracking", [None, {}, {"gclid": ""}, {"gclid": "   ", "utm_campaign": None}, {"gbraid": TRACKING["gbraid"]},
                                      {"wbraid": TRACKING["wbraid"]}, {"gbraid": "g", "wbraid": "w"}],
                         ids=["absent", "empty-object", "empty-gclid", "blank-values", "gbraid-only", "wbraid-only", "gbraid-and-wbraid"])
def test_enquiries_without_a_click_id_or_campaign_names_are_never_queued(client, on, bot, tracking):
    send, _ = SENDERS[bot]
    assert send(client, tracking).status_code == 201
    assert outbox(client) == []


@BOTS
def test_test_enquiries_are_skipped_unless_the_test_switch_is_on(client, on, monkeypatch, bot):
    send, _ = SENDERS[bot]
    assert send(client, TRACKING, test=True, email="t1@example.com", key=MK(1) if bot == "matebot" else HK(1)).status_code == 201
    assert outbox(client) == []
    monkeypatch.setenv("MMAI_HUBSPOT_SYNC_TEST", "1")
    assert send(client, TRACKING, test=True, email="t2@example.com", key=MK(2) if bot == "matebot" else HK(2)).status_code == 201
    assert [o["status"] for o in outbox(client)] == ["queued"]


@BOTS
def test_a_real_enquiry_is_unaffected_by_the_test_switch(client, on, monkeypatch, bot):
    monkeypatch.setenv("MMAI_HUBSPOT_SYNC_TEST", "1")
    send, _ = SENDERS[bot]
    assert send(client, TRACKING).status_code == 201
    assert [o["status"] for o in outbox(client)] == ["queued"]


def test_a_missing_or_unusable_email_is_never_synced():
    assert hubspot.skip_reason({"email": "", "gclid": GCLID, "is_test": 0}) == ("skipped", "no usable email address")
    for bad in (None, "", "   ", "not-an-email", "a b@example.com", "x@y", 42, "a@b.co,c@d.co", "a@b.co\r\nBcc: x@y.co"):
        assert hubspot.skip_reason({"email": bad, "gclid": GCLID, "is_test": 0})[0] == "skipped", bad
    assert hubspot.skip_reason({"email": EMAIL, "gclid": None, "utm_campaign": "", "utm_ad_group": " ", "utm_keyword": None, "is_test": 0}) == \
        ("skipped", "no ad tracking on the enquiry")
    assert hubspot.skip_reason({"email": EMAIL, "gclid": GCLID, "is_test": 0}) is None
    assert hubspot._email("  Mei.Tan@Example.COM ") == "mei.tan@example.com"


@BOTS
def test_enqueue_writes_nothing_for_an_enquiry_that_has_no_email(client, on, bot):
    send, table = SENDERS[bot]
    eid = send(client, TRACKING).json()["id"]
    with transaction(client.db):
        client.db.execute("DELETE FROM hubspot_outbox")
        client.db.execute(f"UPDATE {table} SET email='' WHERE id=?", (eid,))
        assert hubspot.enqueue_in_transaction(client.db, bot, eid) is None
        assert hubspot.enqueue_in_transaction(client.db, bot, 99999) is None      # an enquiry that does not exist
    assert outbox(client) == []


@BOTS
def test_rows_made_while_hubspot_is_off_are_held_and_never_back_filled(client, monkeypatch, bot):
    send, _ = SENDERS[bot]
    assert send(client, TRACKING).status_code == 201                              # MMAI_HUBSPOT unset: off
    o = one(client)
    assert (o["status"], o["last_error"]) == ("held", hubspot.HELD_OFF)
    monkeypatch.setenv("MMAI_HUBSPOT", "1")                                       # switched on later ...
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", TOKEN)
    fake = FakeHubSpot()
    assert run(client, fake) == ZERO and fake.calls == []                         # ... the held row is not released
    assert one(client)["status"] == "held"


def test_staff_phone_entry_never_queues_a_sync(client, on):
    a = good_answers(email="phone.entry@example.com", channel="Phone")
    refused = client.post("/api/enquiries", json={**a, "tracking": TRACKING}, headers={"X-Submission-Key": MK(8)})
    assert refused.status_code == 422                                             # the staff route does not take tracking at all
    r = client.post("/api/enquiries", json=a, headers={"X-Submission-Key": MK(9)})
    assert r.status_code == 201, r.text
    assert outbox(client) == []                                                   # and a phone enquiry never gets a sync row


@BOTS
def test_a_rejected_submission_leaves_no_row(client, on, bot):
    send, table = SENDERS[bot]
    assert send(client, TRACKING, first_name="").status_code == 422
    assert outbox(client) == [] and client.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_enqueue_never_raises_whatever_goes_wrong_inside_it(client, on, monkeypatch):
    eid = mate(client, TRACKING).json()["id"]
    with transaction(client.db):
        client.db.execute("DELETE FROM hubspot_outbox")
        assert hubspot.enqueue_in_transaction(client.db, "no-such-source", eid) is None     # an unknown source (KeyError inside)
        monkeypatch.setattr(hubspot, "skip_reason", Mock(side_effect=ValueError("synthetic fault")))
        assert hubspot.enqueue_in_transaction(client.db, "matebot", eid) is None             # a fault in the eligibility test
    assert outbox(client) == []


def test_the_row_is_written_in_the_enquirys_own_transaction(client, on):
    def hook(c, eid):
        assert hubspot.enqueue_in_transaction(c, "matebot", eid) == "queued"
        assert c.execute("SELECT COUNT(*) FROM hubspot_outbox").fetchone()[0] == 1     # visible inside the open transaction ...
        raise RuntimeError("the enquiry transaction fails after the row was written")
    with pytest.raises(RuntimeError):
        create_enquiry(client.db, good_answers(email=EMAIL), "Landing page", is_test=False, on_inserted=hook, tracking=TRACKING,
                       use_ai_countries=False)
    assert client.db.execute("SELECT COUNT(*) FROM enquiries").fetchone()[0] == 0     # ... and gone with the rolled-back enquiry
    assert outbox(client) == []

    def hb_hook(c, eid):
        assert hubspot.enqueue_in_transaction(c, "homebot", eid) == "queued"
        raise RuntimeError("the HomeBot transaction fails after the row was written")
    with pytest.raises(RuntimeError):
        homebot.create(client.db, hb_body(email=EMAIL), is_test=False, on_inserted=hb_hook, tracking=TRACKING)
    assert client.db.execute("SELECT COUNT(*) FROM homebot_enquiries").fetchone()[0] == 0
    assert outbox(client) == []


# ============================================================================================ an existing contact is updated
@BOTS
def test_an_existing_contact_is_updated_with_only_the_tracking_properties(client, on, bot):
    send, _ = SENDERS[bot]
    fake = FakeHubSpot()
    cid = fake.add(EMAIL, firstname="Original", lastname="Name", phone="+61 400 111 222", lifecyclestage="customer",
                   hs_lead_status="OPEN", campaign="an older campaign")
    eid = send(client, TRACKING).json()["id"]
    assert run(client, fake) == {**ZERO, "sent": 1}
    assert fake.ops() == ["search", "update"]
    search, update = fake.calls
    assert (search["method"], search["path"]) == ("POST", "/crm/v3/objects/contacts/search")
    assert search["body"] == {"filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": EMAIL}]}],
                              "properties": ["email"], "limit": 2}                       # the lower-case address, whatever was typed
    assert (update["method"], update["path"]) == ("PATCH", f"/crm/v3/objects/contacts/{cid}")
    assert update["body"] == {"properties": EXPECTED}                                    # only the four tracking properties
    assert set(update["body"]) == {"properties"}
    contact = fake.contacts[cid]                                                         # nothing else on the contact changed
    assert (contact["firstname"], contact["lastname"], contact["phone"]) == ("Original", "Name", "+61 400 111 222")
    assert (contact["lifecyclestage"], contact["hs_lead_status"]) == ("customer", "OPEN")
    assert contact["campaign"] == TRACKING["utm_campaign"] and len(fake.contacts) == 1   # the newer value replaces the old one
    o = one(client)
    assert (o["status"], o["action"], o["hubspot_contact_id"], o["attempts"], o["last_error"], o["note"], o["enquiry_id"]) == \
        ("sent", "updated", cid, 1, None, None, eid)
    assert_client_rules(fake)


@BOTS
def test_the_row_holds_no_personal_data_and_no_tracking_value(client, on, bot):
    send, _ = SENDERS[bot]
    fake = FakeHubSpot()
    fake.add(EMAIL)
    send(client, TRACKING)
    run(client, fake)
    blob = json.dumps(outbox(client))
    for needle in (EMAIL, "Test", "Person", "Mei", "Tan", "0400", GCLID, TRACKING["utm_campaign"], TRACKING["utm_keyword"], TOKEN):
        assert needle not in blob, needle


@BOTS
def test_values_are_written_exactly_as_stored(client, on, bot):
    send, table = SENDERS[bot]
    assert 80 <= len(GCLID) <= 100 and GCLID not in (GCLID.lower(), GCLID.upper()) and "-" in GCLID and "_" in GCLID
    odd = "Été  \"Melbourne\" <b>& more</b> + 100%"                           # inner double space, quotes, markup, accents
    eid = send(client, {**TRACKING, "utm_keyword": odd}).json()["id"]
    stored = row(client.db.execute(f"SELECT gclid, utm_keyword, utm_campaign, utm_ad_group FROM {table} WHERE id=?", (eid,)))
    assert stored["utm_keyword"] == odd and stored["gclid"] == GCLID
    fake = FakeHubSpot()
    run(client, fake)
    props = fake.calls[-1]["body"]["properties"]
    assert props["hs_google_click_id"] == stored["gclid"] == GCLID
    assert props["search_term"] == stored["utm_keyword"] == odd
    assert props["campaign"] == stored["utm_campaign"] and props["ad_group"] == stored["utm_ad_group"]
    assert GCLID.encode("ascii") in fake.calls[-1]["raw"]                                # the bytes on the wire carry it untouched
    assert props["campaign"] != props["campaign"].lower() and "_" in props["campaign"]  # no case change
    assert_client_rules(fake)


@BOTS
@pytest.mark.parametrize("given, props", [
    ({"gclid": GCLID}, {"hs_google_click_id": GCLID}),
    ({"utm_campaign": "Brand-Melbourne"}, {"campaign": "Brand-Melbourne"}),
    ({"utm_keyword": "furnished apartment"}, {"search_term": "furnished apartment"}),
    ({"utm_ad_group": "AG-1"}, {"ad_group": "AG-1"}),
    ({"gclid": GCLID, "gbraid": "g", "wbraid": "w", "utm_campaign": "C"}, {"hs_google_click_id": GCLID, "campaign": "C"}),
], ids=["gclid", "campaign", "keyword", "ad-group", "gbraid-and-wbraid-are-not-sent"])
def test_only_the_values_that_exist_are_sent(client, on, bot, given, props):
    send, _ = SENDERS[bot]
    fake = FakeHubSpot()
    fake.add(EMAIL, campaign="keep me?")
    send(client, given)
    run(client, fake)
    assert fake.calls[-1]["body"] == {"properties": props}                               # nothing else, in particular nothing empty
    assert_client_rules(fake)


def test_the_mapping_is_the_one_the_client_verified():
    assert dict(hubspot.TRACKING_PROPERTIES) == {"gclid": "hs_google_click_id", "utm_keyword": "search_term",
                                                 "utm_campaign": "campaign", "utm_ad_group": "ad_group"}
    assert hubspot.ALLOWED_PROPERTIES == {"email", "firstname", "lastname", "phone", "hs_google_click_id", "search_term", "campaign", "ad_group"}
    assert set(hubspot.TRIGGER_COLUMNS) == {"gclid", "utm_campaign", "utm_ad_group", "utm_keyword"}
    assert not any(k in p for p in hubspot.ALLOWED_PROPERTIES for k in ("lifecycle", "lead", "gbraid", "wbraid"))
    assert hubspot.API_BASE == "https://api.hubapi.com"


@pytest.mark.parametrize("props", [
    {"lifecyclestage": "lead"}, {"hs_lead_status": "NEW"}, {"hs_lifecyclestage_lead_date": "1"}, {"lifecycle": "x"},
    {"campaign": ""}, {"campaign": None}, {"campaign": "   "}, {"campaign": 5}, {"campaign": "ok", "lifecyclestage": "x"},
    {"campaign": "ok", "ad_group": ""}, {}, None, [],
])
def test_the_last_line_of_defence_refuses_lifecycle_names_and_empty_values(props):
    with pytest.raises(hubspot.HubSpotPayloadRefused):
        hubspot.check_properties(props)
    fake = FakeHubSpot()
    client_ = hubspot.HubSpotClient(fake)
    with pytest.raises(hubspot.HubSpotPayloadRefused):
        client_.update("1", props)
    with pytest.raises(hubspot.HubSpotPayloadRefused):
        client_.create(props)
    assert fake.calls == []                                                              # refused before anything was sent


def test_even_a_changed_mapping_cannot_put_a_lifecycle_property_on_the_wire(client, on, monkeypatch):
    monkeypatch.setattr(hubspot, "TRACKING_PROPERTIES", (("gclid", "lifecyclestage"),))   # a future edit gone wrong
    fake = FakeHubSpot()
    fake.add(EMAIL)
    mate(client, TRACKING)
    assert run(client, fake)["failed"] == 1
    assert fake.ops() == ["search"]                                                      # the search only: no write request was built
    assert one(client)["last_error"] == "HubSpotPayloadRefused"


# ================================================================================================= a new contact is created
@BOTS
def test_a_new_contact_is_created_with_its_details_and_the_tracking(client, on, bot):
    send, table = SENDERS[bot]
    eid = send(client, TRACKING).json()["id"]
    e = row(client.db.execute(f"SELECT first_name, last_name, phone_code, phone FROM {table} WHERE id=?", (eid,)))
    fake = FakeHubSpot()
    assert run(client, fake) == {**ZERO, "sent": 1}
    assert fake.ops() == ["search", "create"]
    create = fake.calls[1]
    assert (create["method"], create["path"]) == ("POST", "/crm/v3/objects/contacts")
    assert create["body"] == {"properties": {"email": EMAIL, "firstname": e["first_name"], "lastname": e["last_name"],
                                             "phone": f"{e['phone_code']} {e['phone']}", **EXPECTED}}
    cid = next(iter(fake.contacts))
    o = one(client)
    assert (o["status"], o["action"], o["hubspot_contact_id"], o["note"]) == ("sent", "created", cid, None)
    assert_client_rules(fake)


def test_blank_name_or_phone_are_left_out_and_the_other_code_is_dropped():
    blank = {"first_name": "", "last_name": "  ", "phone_code": "+61", "phone": ""}
    assert hubspot.new_contact_properties(blank, "a@b.co") == {"email": "a@b.co"}
    assert hubspot.new_contact_properties({"first_name": None, "last_name": None, "phone": None, "phone_code": None}, "a@b.co") == {"email": "a@b.co"}
    assert hubspot.new_contact_properties({**blank, "first_name": "Ann", "phone": "0400 1", "phone_code": "other"}, "a@b.co") == \
        {"email": "a@b.co", "firstname": "Ann", "phone": "0400 1"}
    assert hubspot.new_contact_properties({**blank, "last_name": "Lee", "phone": "412 345 678"}, "a@b.co") == \
        {"email": "a@b.co", "lastname": "Lee", "phone": "+61 412 345 678"}


def test_values_are_read_from_the_enquiry_when_the_sync_runs(client, on):
    eid = mate(client, TRACKING).json()["id"]
    with transaction(client.db):                                                         # a staff correction before the sync ran
        client.db.execute("UPDATE enquiries SET first_name=?, last_name=?, phone='0411 222 333' WHERE id=?", ("Corrected", "Spelling", eid))
    fake = FakeHubSpot()
    run(client, fake)
    props = fake.calls[1]["body"]["properties"]
    assert (props["firstname"], props["lastname"], props["phone"]) == ("Corrected", "Spelling", "+61 0411 222 333")


# ====================================================================================================== 409 and duplicates
@BOTS
def test_a_409_on_create_searches_again_and_updates_that_contact(client, on, bot):
    send, _ = SENDERS[bot]
    fake = FakeHubSpot()
    cid = fake.add(EMAIL, firstname="Created meanwhile")
    fake.script["search"].append(_resp(200, {"total": 0, "results": []}))                # the first search cannot see it yet
    send(client, TRACKING)
    assert run(client, fake) == {**ZERO, "sent": 1}
    assert fake.ops() == ["search", "create", "search", "update"]
    assert fake.calls[1]["body"]["properties"]["email"] == EMAIL                         # it did try to create first
    assert fake.calls[3]["path"] == f"/crm/v3/objects/contacts/{cid}" and fake.calls[3]["body"] == {"properties": EXPECTED}
    o = one(client)
    assert (o["status"], o["action"], o["hubspot_contact_id"], o["note"]) == ("sent", "updated", cid, hubspot.CONFLICT_NOTE)
    assert len(fake.contacts) == 1 and fake.contacts[cid]["firstname"] == "Created meanwhile"
    assert_client_rules(fake)


def test_a_409_the_search_still_cannot_see_is_retried_later(client, on):
    fake = FakeHubSpot()
    fake.add(EMAIL)
    fake.script["search"] += [_resp(200, {"results": []}), _resp(200, {"results": []})]
    mate(client, TRACKING)
    assert run(client, fake) == {**ZERO, "retry": 1}
    o = one(client)
    assert o["status"] == "queued" and o["attempts"] == 1 and o["next_attempt_at"] and "409" in o["last_error"]
    assert fake.ops() == ["search", "create", "search"]
    assert run(client, fake) == ZERO                                                     # not due yet
    assert run(client, fake, now=later(2))["sent"] == 1                                  # after the back-off the search finds it
    o = one(client)
    assert (o["status"], o["action"]) == ("sent", "updated") and len(fake.contacts) == 1


def test_more_than_one_contact_with_the_email_updates_the_first_and_leaves_a_note(client, on):
    fake = FakeHubSpot()
    first, second = fake.add(EMAIL), fake.add(EMAIL)
    mate(client, TRACKING)
    run(client, fake)
    assert fake.ops() == ["search", "update"] and fake.calls[1]["path"] == f"/crm/v3/objects/contacts/{first}"
    assert "campaign" not in fake.contacts[second]                                       # only the first one was touched
    o = one(client)
    assert (o["status"], o["action"], o["hubspot_contact_id"], o["note"]) == ("sent", "updated", first, hubspot.DUPLICATE_NOTE)
    assert "@" not in o["note"] and EMAIL not in o["note"]


# ========================================================================================== retries, failures, the back-off
def test_429_is_retried_later_and_retry_after_is_honoured(client, on):
    fake = FakeHubSpot()
    fake.script["search"].append(_resp(429, {"status": "error", "message": "secondly limit"}, {"Retry-After": "300"}))
    mate(client, TRACKING, email="a1@example.com", key=MK(1))
    mate(client, TRACKING, email="a2@example.com", key=MK(2))
    counts = run(client, fake)
    assert counts == {**ZERO, "retry": 1} and fake.ops() == ["search"]                   # the pass stopped: the second row was not touched
    first, second = outbox(client)
    assert (first["status"], first["attempts"], first["last_error"]) == ("queued", 1, "search: HTTP 429")
    assert (second["status"], second["attempts"]) == ("queued", 0)
    wait = (datetime.fromisoformat(first["next_attempt_at"]) - datetime.now(timezone.utc)).total_seconds()
    assert 290 <= wait <= 305                                                             # Retry-After (300 s) beats the 1 minute back-off
    assert run(client, fake)["sent"] == 1                                                 # row 1 is not due yet; row 2 goes out
    assert [o["status"] for o in outbox(client)] == ["queued", "sent"]


def test_the_back_off_grows_and_a_silly_retry_after_is_ignored(client, on):
    assert [hubspot._backoff(n, now=datetime(2026, 12, 1, tzinfo=timezone.utc)) for n in (1, 2, 3, 4, 5, 6)] == \
        [f"2026-12-01T{h}+00:00" for h in ("00:01:00", "00:05:00", "00:15:00", "01:00:00", "04:00:00", "04:00:00")]
    assert hubspot._retry_after({"Retry-After": "120"}) == 120 and hubspot._retry_after({"retry-after": " 7 "}) == 7
    for bad in ("soon", "-5", "999999", "", None):
        assert hubspot._retry_after({"Retry-After": bad}) is None
    assert hubspot._retry_after({}) is None and hubspot._retry_after(None) is None


RETRYABLE = [
    pytest.param(lambda: _resp(500, {"message": "boom"}), id="500"),
    pytest.param(lambda: _resp(502, b"<html>bad gateway</html>"), id="502-html"),
    pytest.param(lambda: _resp(503, {}, {"Retry-After": "1"}), id="503"),
    pytest.param(lambda: _resp(429, {}), id="429"),
    pytest.param(lambda: OSError("connection reset"), id="oserror"),
    pytest.param(lambda: socket.timeout("timed out"), id="timeout"),
    pytest.param(lambda: urlerror.URLError("no route to host"), id="urlerror"),
    pytest.param(lambda: _resp(200, b"this is not json"), id="unreadable-200"),
    pytest.param(lambda: _resp(200, {"results": [{"id": "../../etc/passwd"}]}), id="unsafe-id-in-200"),
]


@pytest.mark.parametrize("step", RETRYABLE)
def test_transient_failures_are_retried_with_back_off_then_fail_after_the_bounded_attempts(client, on, step):
    fake = FakeHubSpot()
    fake.script["search"] = [step() for _ in range(20)]
    mate(client, TRACKING)
    seen = []
    for attempt in range(1, hubspot.MAX_ATTEMPTS + 3):
        run(client, fake, now=later(60 * 24 * attempt))                                    # far enough ahead that every back-off has elapsed
        o = one(client)
        seen.append((o["status"], o["attempts"]))
    assert seen[:4] == [("queued", 1), ("queued", 2), ("queued", 3), ("queued", 4)]
    assert seen[4:] == [("failed", hubspot.MAX_ATTEMPTS)] * 3
    assert len(fake.calls) == hubspot.MAX_ATTEMPTS                                        # bounded: no sixth request, a failed row is not picked up again
    assert f"gave up after {hubspot.MAX_ATTEMPTS} attempts" in one(client)["last_error"]
    assert "@" not in one(client)["last_error"]


def test_a_failure_on_the_write_step_is_retried_too(client, on):
    fake = FakeHubSpot()
    fake.add(EMAIL)
    fake.script["update"] += [_resp(503), _resp(500)]
    mate(client, TRACKING)
    assert run(client, fake)["retry"] == 1 and one(client)["last_error"] == "update: HTTP 503"
    assert run(client, fake, now=later(2))["retry"] == 1 and one(client)["last_error"] == "update: HTTP 500"
    assert run(client, fake, now=later(30))["sent"] == 1
    o = one(client)
    assert (o["status"], o["attempts"], o["last_error"], o["action"]) == ("sent", 3, None, "updated")   # the error text is cleared on success
    assert fake.ops() == ["search", "update"] * 3


def test_a_timeout_after_the_create_went_out_is_retried_without_a_duplicate(client, on):
    fake = FakeHubSpot()

    def created_then_timed_out(f, payload, path):
        f._create(payload, path)                                                          # HubSpot DID create the contact ...
        raise socket.timeout("timed out waiting for the answer")                          # ... but the answer never arrived
    fake.script["create"].append(created_then_timed_out)
    mate(client, TRACKING)
    assert run(client, fake) == {**ZERO, "retry": 1}
    o = one(client)
    assert o["status"] == "queued" and "network failure" in o["last_error"] and len(fake.contacts) == 1
    assert run(client, fake, now=later(5))["sent"] == 1                                   # the retry searches first, so it finds that contact
    assert fake.ops() == ["search", "create", "search", "update"] and len(fake.contacts) == 1
    o = one(client)
    assert (o["status"], o["action"]) == ("sent", "updated")
    assert_client_rules(fake)


def test_a_400_fails_at_once_with_the_status_and_category_only(client, on):
    fake = FakeHubSpot()
    fake.script["create"].append(_resp(400, {"status": "error", "category": "VALIDATION_ERROR",
                                             "message": f'Property values were not valid: [{{"message":"{EMAIL} is not valid {TOKEN}"}}]'}))
    mate(client, TRACKING)
    assert run(client, fake) == {**ZERO, "failed": 1}
    o = one(client)
    assert (o["status"], o["attempts"], o["last_error"]) == ("failed", 1, "create: HTTP 400 VALIDATION_ERROR")
    assert EMAIL not in repr(o) and TOKEN not in repr(o) and GCLID not in repr(o)
    assert run(client, fake, now=later(24 * 60)) == ZERO and len(fake.calls) == 2         # never retried: the search and the one create


@pytest.mark.parametrize("status", [400, 404, 405, 413, 415, 422])
def test_other_4xx_answers_fail_at_once(client, on, status):
    fake = FakeHubSpot()
    fake.add(EMAIL)
    fake.script["update"].append(_resp(status, {"category": "OBJECT_NOT_FOUND"}))
    mate(client, TRACKING)
    assert run(client, fake)["failed"] == 1
    assert one(client)["last_error"] == f"update: HTTP {status} OBJECT_NOT_FOUND"
    assert run(client, fake, now=later(24 * 60)) == ZERO


@pytest.mark.parametrize("body", [b"not json", b"[]", b"", json.dumps({"category": "lower case"}).encode(),
                                  json.dumps({"category": "HAS SPACES AND an@email.com"}).encode(), json.dumps({"category": 7}).encode(),
                                  json.dumps({"category": "X" * 80}).encode(), json.dumps({"message": EMAIL}).encode()],
                         ids=["not-json", "array", "empty", "lower-case", "spaces-and-email", "number", "too-long", "no-category"])
def test_only_a_plain_constant_is_kept_from_an_error_body(client, on, body):
    fake = FakeHubSpot()
    fake.script["search"].append(_resp(400, body))
    mate(client, TRACKING)
    run(client, fake)
    assert one(client)["last_error"] == "search: HTTP 400"


@pytest.mark.parametrize("status, category", [(401, "INVALID_AUTHENTICATION"), (403, "MISSING_SCOPES")])
def test_a_refused_token_fails_that_row_and_pauses_the_rest_of_the_queue(client, on, monkeypatch, status, category):
    fake = FakeHubSpot()
    fake.script["search"].append(_resp(status, {"status": "error", "category": category, "message": "the token is not valid"}))
    mate(client, TRACKING, email="a1@example.com", key=MK(1))
    mate(client, TRACKING, email="a2@example.com", key=MK(2))
    assert run(client, fake) == {**ZERO, "failed": 1}
    first, second = outbox(client)
    assert (first["status"], first["last_error"]) == ("failed", f"search: HTTP {status} {category}")
    assert (second["status"], second["attempts"]) == ("queued", 0)                        # the rest of the queue was left alone
    assert run(client, fake) == ZERO and len(fake.calls) == 1                             # and stays alone while the worker is paused
    monkeypatch.setattr(hubspot, "_auth_pause_until", 0.0)                                # (the pause ends by itself, or at a restart)
    assert run(client, fake)["sent"] == 1
    assert [o["status"] for o in outbox(client)] == ["failed", "sent"]


def test_a_conflict_on_search_or_update_is_a_race_and_is_retried(client, on):
    fake = FakeHubSpot()
    fake.add(EMAIL)
    fake.script["update"].append(_resp(409, {"category": "CONFLICT"}))
    mate(client, TRACKING)
    assert run(client, fake)["retry"] == 1 and one(client)["last_error"] == "update: HTTP 409"
    assert run(client, fake, now=later(2))["sent"] == 1


def test_a_201_without_a_readable_id_is_retried_and_the_retry_finds_the_contact(client, on):
    fake = FakeHubSpot()

    def created_but_unreadable(f, payload, path):
        f._create(payload, path)
        return _resp(201, b"<html>proxy page</html>")
    fake.script["create"].append(created_but_unreadable)
    mate(client, TRACKING)
    assert run(client, fake)["retry"] == 1
    assert run(client, fake, now=later(2))["sent"] == 1 and len(fake.contacts) == 1
    assert one(client)["action"] == "updated"


def test_limit_bounds_one_pass(client, on):
    fake = FakeHubSpot()
    for i in range(1, 4):
        mate(client, TRACKING, email=f"lim{i}@example.com", key=MK(i))
    assert run(client, fake, limit=2)["sent"] == 2
    assert [o["status"] for o in outbox(client)] == ["sent", "sent", "queued"]
    assert run(client, fake)["sent"] == 1


# ============================================================================================================= the transport
class _Opener:
    """Stands in for urllib's opener: records the request, then answers with a scripted response or raises."""

    def __init__(self, result):
        self.result, self.requests = result, []

    def open(self, req, timeout=None):
        self.requests.append((req, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class _Resp:
    def __init__(self, status, body=b"{}", headers=None):
        self.status, self._body, self.headers = status, body, headers or {}

    def read(self, n=-1):
        return self._body if n is None or n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_the_transport_only_talks_to_the_hubspot_host_over_https():
    opener = _Opener(_Resp(200))
    for url in ("http://api.hubapi.com/crm/v3/objects/contacts", "https://evil.example/crm/v3/objects/contacts",
                "https://api.hubapi.com.evil.example/x", "https://api.hubapi.com", "https://api.hubapi.com@evil.example/x",
                "file:///etc/passwd", "ftp://api.hubapi.com/x"):
        with pytest.raises(hubspot.HubSpotConfigError):
            hubspot._default_http("POST", url, b"{}", {}, 5, opener=opener)
    with pytest.raises(hubspot.HubSpotConfigError):
        hubspot._default_http("GET", hubspot.API_BASE + "/x", None, {}, 5, opener=opener)
    assert opener.requests == []                                                          # refused before any request was made


def test_the_transport_refuses_redirects_and_never_follows_them():
    url = hubspot.API_BASE + hubspot.CONTACTS_PATH
    for result in (urlerror.HTTPError(url, 307, "Temporary Redirect", {"Location": "https://evil.example/"}, None), _Resp(302)):
        with pytest.raises(hubspot.HubSpotRejected, match="redirect refused"):
            hubspot._default_http("POST", url, b"{}", {"Authorization": "Bearer " + TOKEN}, 5, opener=_Opener(result))
    assert hubspot._NoRedirect().redirect_request(Mock(), None, 302, "Found", {}, "https://evil.example/") is None
    assert any(isinstance(h, hubspot._NoRedirect) for h in hubspot.build_opener().handlers)
    assert any(isinstance(h, hubspot._NoRedirect) for h in hubspot._OPENER.handlers)


def test_the_transport_sends_the_request_it_was_given_and_returns_every_answer():
    url = hubspot.API_BASE + hubspot.CONTACTS_PATH + "/9"
    opener = _Opener(_Resp(201, b'{"id":"9"}', {"Content-Type": "application/json"}))
    out = hubspot._default_http("PATCH", url, b'{"properties":{"campaign":"x"}}', {"Authorization": "Bearer t0k3n-value", "Content-Type": "application/json"}, 7, opener=opener)
    req, timeout = opener.requests[0]
    assert (req.get_method(), req.full_url, req.data, timeout) == ("PATCH", url, b'{"properties":{"campaign":"x"}}', 7)
    assert req.get_header("Authorization") == "Bearer t0k3n-value"
    assert out == (201, {"content-type": "application/json"}, b'{"id":"9"}')
    import io
    err = urlerror.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "5"}, io.BytesIO(b'{"category":"RATE_LIMITS"}'))
    assert hubspot._default_http("PATCH", url, b"{}", {}, 5, opener=_Opener(err)) == (429, {"retry-after": "5"}, b'{"category":"RATE_LIMITS"}')


def test_network_failures_become_one_retryable_class_without_their_message():
    url = hubspot.API_BASE + hubspot.CONTACTS_PATH
    for exc in (urlerror.URLError("secret " + TOKEN), socket.timeout("secret " + TOKEN), ConnectionResetError("secret " + TOKEN), OSError("secret " + TOKEN)):
        with pytest.raises(hubspot.HubSpotUnavailable) as e:
            hubspot._default_http("POST", url, b"{}", {"Authorization": "Bearer " + TOKEN}, 5, opener=_Opener(exc))
        assert TOKEN not in str(e.value) and "secret" not in str(e.value)
        assert str(e.value) == f"network failure: {type(exc).__name__}"


def test_every_request_has_a_timeout_and_the_fixed_host(client, on):
    fake = FakeHubSpot()
    mate(client, TRACKING)
    run(client, fake)
    assert hubspot.TIMEOUT_S > 0 and {c["timeout"] for c in fake.calls} == {hubspot.TIMEOUT_S}
    assert {urlsplit(c["url"]).netloc for c in fake.calls} == {"api.hubapi.com"}


# ====================================================================================================== the token stays secret
def test_the_token_never_appears_in_a_row_a_log_an_error_or_an_object(client, on, caplog):
    caplog.set_level(logging.DEBUG)
    leak = f"leak {TOKEN} {EMAIL}"
    scenarios = [
        ("search", OSError(leak)), ("search", _resp(500, {"message": leak})), ("update", _resp(400, {"category": "VALIDATION_ERROR", "message": leak})),
        ("search", RuntimeError(leak)), ("search", _resp(401, {"category": "INVALID_AUTHENTICATION", "message": leak})),
        ("search", _resp(429, {"message": leak}, {"Retry-After": "5"})),
    ]
    fakes = []
    for i, (step, answer) in enumerate(scenarios, start=1):
        fake = FakeHubSpot()
        fake.add(f"leak{i}@example.com")
        fake.script[step].append(answer)
        mate(client, TRACKING, email=f"leak{i}@example.com", key=MK(i))
        run(client, fake)
        monkey_pause = hubspot._auth_pause_until
        hubspot._auth_pause_until = 0.0                                                    # keep each scenario independent of the 401 pause
        fakes.append(fake)
        del monkey_pause
    assert fakes[0].calls[0]["headers"]["Authorization"] == "Bearer " + TOKEN              # the token WAS used ...
    dump = json.dumps(outbox(client)) + json.dumps(hubspot.status(client.db)) + caplog.text
    assert TOKEN not in dump and "leak " not in dump and EMAIL not in dump                  # ... and is nowhere in what was stored or logged
    assert not any(TOKEN in str(getattr(r, "args", "")) + r.getMessage() for r in caplog.records)
    # direct client errors, too
    for answer in (OSError(leak), _resp(500, {"message": leak}), _resp(400, {"category": "VALIDATION_ERROR", "message": leak}), _resp(401, {"message": leak})):
        fake = FakeHubSpot()
        fake.script["search"].append(answer)
        with pytest.raises(hubspot.HubSpotError) as e:
            hubspot.HubSpotClient(fake).find(EMAIL)
        assert TOKEN not in str(e.value) and "leak" not in str(e.value) and TOKEN not in repr(e.value)


def test_the_token_is_read_when_used_and_held_by_no_object(client, on, monkeypatch):
    fake = FakeHubSpot()
    c = hubspot.HubSpotClient(fake)
    assert TOKEN not in repr(vars(c)) and not any(TOKEN in repr(v) for v in vars(hubspot).values())
    c.find(EMAIL)
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", "hs-test-token-the-rotated-0002")
    c.find(EMAIL)
    assert [call["headers"]["Authorization"] for call in fake.calls] == ["Bearer " + TOKEN, "Bearer hs-test-token-the-rotated-0002"]
    assert TOKEN not in repr(vars(c)) and "rotated" not in repr(vars(c)) and not any("rotated" in repr(v) for v in vars(hubspot).values())
    monkeypatch.delenv("HUBSPOT_ACCESS_TOKEN")
    with pytest.raises(hubspot.HubSpotConfigError):
        c.find(EMAIL)
    assert len(fake.calls) == 2                                                            # no token: no request


# =============================================================================================== switch off and no token
@pytest.mark.parametrize("token", ["bad token with spaces", "tab\there-token", "short", "x" * 2000, "café-token-value"])
def test_a_malformed_token_is_a_configuration_problem_and_nothing_is_sent(client, monkeypatch, token):
    monkeypatch.setenv("MMAI_HUBSPOT", "1")
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", token)
    mate(client, TRACKING)
    fake = FakeHubSpot()
    assert hubspot.config_problem() == "HUBSPOT_ACCESS_TOKEN malformed"
    assert run(client, fake) == ZERO and fake.calls == []
    assert one(client)["status"] == "queued"
    with pytest.raises(hubspot.HubSpotConfigError):
        hubspot.HubSpotClient(fake).find(EMAIL)


def test_without_a_token_nothing_is_sent_and_rows_stay_queued(client, monkeypatch, caplog):
    monkeypatch.setenv("MMAI_HUBSPOT", "1")                                                # on, but no token
    mate(client, TRACKING)
    fake = FakeHubSpot()
    for _ in range(3):
        assert run(client, fake) == ZERO
    assert fake.calls == []
    o = one(client)
    assert (o["status"], o["attempts"]) == ("queued", 0)
    s = hubspot.status(client.db)
    assert s["config_problem"] == "HUBSPOT_ACCESS_TOKEN missing" and s["token_present"] is False and s["counts"] == {"queued": 1}
    assert sum("not attempted" in r.getMessage() for r in caplog.records) == 1             # said once, not once per pass
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", TOKEN)                                      # the token arrives later: the queued row goes out
    assert run(client, fake)["sent"] == 1


def test_with_the_switch_off_nothing_is_sent_and_the_database_is_not_even_read(client, on, monkeypatch):
    mate(client, TRACKING)
    monkeypatch.setenv("MMAI_HUBSPOT", "0")
    fake = FakeHubSpot()
    before = outbox(client)
    assert run(client, fake) == ZERO and fake.calls == [] and outbox(client) == before
    for off in ("", "0", "true", "yes", "on", " ", "2"):
        monkeypatch.setenv("MMAI_HUBSPOT", off)
        assert hubspot.mode() == "off" and not hubspot.sync_enabled()
    sentinel = Mock()
    assert hubspot.deliver_pending(sentinel, http=fake) == ZERO and not sentinel.method_calls
    monkeypatch.setenv("MMAI_HUBSPOT", " 1 ")
    assert hubspot.mode() == "on"


def test_the_shipped_defaults_are_off_and_empty():
    assert hubspot.mode() == "off" and not hubspot.sync_enabled() and not hubspot.sync_test_allowed()
    assert hubspot.config_problem() is None and hubspot._token() == ""
    assert hubspot.initial_status() == ("held", hubspot.HELD_OFF)


# ================================================================================================== the worker's entry point
def test_the_worker_queue_is_registered_and_runs_only_when_switched_on(monkeypatch):
    mode, deliver = notifications.queues()["hubspot_sync"]
    assert mode is hubspot.mode and deliver is hubspot.deliver_pending
    monkeypatch.setenv("MMAI_NOTIFICATIONS", "1")
    sentinel = Mock()
    assert notifications.dispatch_once(sentinel, "hubspot_sync") is None and not sentinel.method_calls   # off: nothing is read
    monkeypatch.setenv("MMAI_HUBSPOT", "1")
    monkeypatch.setattr(notifications, "assert_not_guarded", lambda *a: None)
    called = Mock(return_value={"sent": 0})
    monkeypatch.setattr(hubspot, "deliver_pending", called)
    notifications.dispatch_once(sentinel, "hubspot_sync")
    called.assert_called_once_with(sentinel, limit=25)


def test_start_launches_the_hubspot_worker_only_when_switched_on(monkeypatch):
    stop = threading.Event()
    monkeypatch.setenv("MMAI_NOTIFICATIONS", "1")
    monkeypatch.setenv("MMAI_MAIL_MODE", "off")
    monkeypatch.setenv("MMAI_ALERT_MODE", "off")
    monkeypatch.setattr(notifications, "_stop", stop)
    monkeypatch.setattr(notifications, "_threads", {})
    monkeypatch.setattr(notifications, "assert_not_guarded", lambda *a: None)
    monkeypatch.setattr(hubspot, "deliver_pending", Mock(return_value={}))
    assert notifications.start(object()) == []                                             # every queue is off: no thread
    monkeypatch.setenv("MMAI_HUBSPOT", "1")
    workers = notifications.start(object())
    try:
        assert [w.name for w in workers] == ["mmai-hubspot_sync"]
    finally:
        stop.set()
        for w in workers:
            w.join(5)
    assert all(not w.is_alive() for w in workers)


def test_both_bots_end_to_end_through_the_worker_entry_point(client, on, monkeypatch):
    monkeypatch.setenv("MMAI_NOTIFICATIONS", "1")
    fake = FakeHubSpot()
    monkeypatch.setattr(hubspot, "_default_http", fake)                                    # the default transport, replaced: still no network
    assert mate(client, TRACKING, email="mate.visitor@example.com").status_code == 201
    assert home(client, TRACKING, email="home.visitor@example.com").status_code == 201
    out = notifications.dispatch_once(client.db, "hubspot_sync")
    assert out == {**ZERO, "sent": 1 + 1}
    by_email = {p["email"]: p for p in fake.contacts.values()}
    assert set(by_email) == {"mate.visitor@example.com", "home.visitor@example.com"}
    for props in by_email.values():
        assert {k: props[k] for k in EXPECTED} == EXPECTED
    assert [(o["source"], o["status"], o["action"]) for o in outbox(client)] == [("matebot", "sent", "created"), ("homebot", "sent", "created")]
    assert_client_rules(fake)


# ================================================================================================ idempotency and lifecycle
@BOTS
def test_a_replayed_submission_keeps_one_row(client, on, bot):
    send, _ = SENDERS[bot]
    first = send(client, TRACKING)
    again = send(client, TRACKING)                                                         # same key and answers: the replay
    assert first.status_code == 201 and again.status_code == 200 and again.json().get("replayed") is True
    assert len(outbox(client)) == 1
    send(client, {"utm_campaign": "A different tracking object on the retry"})
    assert len(outbox(client)) == 1 and one(client)["enquiry_id"] == first.json()["id"]


@BOTS
def test_enqueueing_twice_for_one_enquiry_still_writes_one_row(client, on, bot):
    send, _ = SENDERS[bot]
    eid = send(client, TRACKING).json()["id"]
    with transaction(client.db):
        assert hubspot.enqueue_in_transaction(client.db, bot, eid) == "queued"
        assert hubspot.enqueue_in_transaction(client.db, bot, eid) == "queued"
    assert len(outbox(client)) == 1


def test_the_same_enquiry_number_in_the_two_bots_gets_two_independent_rows(client, on):
    m = mate(client, TRACKING, email="m@example.com").json()["id"]
    h = home(client, TRACKING, email="h@example.com").json()["id"]
    assert m == h == 1                                                                     # the two tables count separately
    assert [(o["source"], o["enquiry_id"]) for o in outbox(client)] == [("matebot", 1), ("homebot", 1)]


def test_deleting_an_enquiry_removes_its_row_and_only_its_row(client, on):
    m1 = mate(client, TRACKING, email="m1@example.com", key=MK(1)).json()["id"]
    m2 = mate(client, TRACKING, email="m2@example.com", key=MK(2)).json()["id"]
    h1 = home(client, TRACKING, email="h1@example.com", key=HK(1)).json()["id"]
    assert m1 == h1 == 1 and len(outbox(client)) == 3
    assert client.delete(f"/api/enquiries/{m1}").status_code == 200
    assert {(o["source"], o["enquiry_id"]) for o in outbox(client)} == {("matebot", m2), ("homebot", h1)}   # the HomeBot enquiry with the same number stays
    assert client.delete(f"/api/homebot/enquiries/{h1}").status_code == 200
    assert {(o["source"], o["enquiry_id"]) for o in outbox(client)} == {("matebot", m2)}


def test_clearing_test_data_removes_the_test_rows_and_keeps_the_real_ones(client, on, monkeypatch):
    monkeypatch.setenv("MMAI_HUBSPOT_SYNC_TEST", "1")
    mate(client, TRACKING, test=True, email="t1@example.com", key=MK(1))
    home(client, TRACKING, test=True, email="t2@example.com", key=HK(1))
    real_m = mate(client, TRACKING, email="r1@example.com", key=MK(2)).json()["id"]
    real_h = home(client, TRACKING, email="r2@example.com", key=HK(2)).json()["id"]
    assert len(outbox(client)) == 4
    seed.delete_test_data(client.db)
    assert {(o["source"], o["enquiry_id"]) for o in outbox(client)} == {("matebot", real_m), ("homebot", real_h)}


def test_the_retention_purge_removes_the_rows_with_the_enquiries(client, on):
    mate(client, TRACKING, email="old1@example.com", key=MK(1))
    home(client, TRACKING, email="old2@example.com", key=HK(1))
    kept_m = mate(client, TRACKING, email="new1@example.com", key=MK(2)).json()["id"]
    kept_h = home(client, TRACKING, email="new2@example.com", key=HK(2)).json()["id"]
    old = "2020-01-01T00:00:00+00:00"
    with transaction(client.db):
        client.db.execute("UPDATE enquiries SET last_contact_at=? WHERE id=1", (old,))
        client.db.execute("UPDATE homebot_enquiries SET last_contact_at=? WHERE id=1", (old,))
    assert purge_expired(client.db)["deleted"] == 1 and homebot.purge_expired(client.db) == 1
    assert {(o["source"], o["enquiry_id"]) for o in outbox(client)} == {("matebot", kept_m), ("homebot", kept_h)}


def test_forget_removes_only_the_named_rows(client, on):
    ids = [mate(client, TRACKING, email=f"f{i}@example.com", key=MK(i)).json()["id"] for i in range(1, 4)]
    home(client, TRACKING, email="fh@example.com", key=HK(1))
    with transaction(client.db):
        assert hubspot.forget(client.db, "matebot", ids[:2]) == 2
        assert hubspot.forget(client.db, "matebot", []) == 0
        assert hubspot.forget(client.db, "matebot", [ids[0]]) == 0
    assert [(o["source"], o["enquiry_id"]) for o in outbox(client)] == [("matebot", ids[2]), ("homebot", 1)]
    with transaction(client.db):
        assert hubspot.forget(client.db, "matebot", list(range(1, 1300))) == 1                # chunked: more ids than one statement takes
    assert [o["source"] for o in outbox(client)] == ["homebot"]


@BOTS
def test_a_row_whose_enquiry_is_gone_is_skipped_not_sent(client, on, bot):
    send, table = SENDERS[bot]
    eid = send(client, TRACKING).json()["id"]
    with transaction(client.db):
        client.db.execute(f"DELETE FROM {table} WHERE id=?", (eid,))                       # a delete that bypassed forget()
    fake = FakeHubSpot()
    assert run(client, fake) == {**ZERO, "skipped": 1} and fake.calls == []
    o = one(client)
    assert (o["status"], o["last_error"]) == ("skipped", "enquiry no longer exists")


@BOTS
@pytest.mark.parametrize("change, reason", [
    ("UPDATE {t} SET gclid=NULL, utm_campaign=NULL, utm_ad_group=NULL, utm_keyword=NULL WHERE id=?", "no ad tracking on the enquiry"),
    ("UPDATE {t} SET email='' WHERE id=?", "no usable email address"),
], ids=["tracking-gone", "email-gone"])
def test_an_enquiry_that_no_longer_qualifies_is_skipped_when_the_row_is_sent(client, on, bot, change, reason):
    send, table = SENDERS[bot]
    eid = send(client, TRACKING).json()["id"]
    with transaction(client.db):
        client.db.execute(change.format(t=table), (eid,))
    fake = FakeHubSpot()
    assert run(client, fake) == {**ZERO, "skipped": 1} and fake.calls == []
    o = one(client)
    assert (o["status"], o["last_error"]) == ("skipped", reason)


def test_a_test_row_is_held_when_the_test_switch_goes_off_before_it_is_sent(client, on, monkeypatch):
    monkeypatch.setenv("MMAI_HUBSPOT_SYNC_TEST", "1")
    mate(client, TRACKING, test=True)
    monkeypatch.setenv("MMAI_HUBSPOT_SYNC_TEST", "0")
    fake = FakeHubSpot()
    assert run(client, fake) == {**ZERO, "held": 1} and fake.calls == []
    o = one(client)
    assert (o["status"], o["last_error"]) == ("held", hubspot.HELD_TEST)


def test_a_test_enquiry_reaches_hubspot_when_the_test_switch_is_on(client, on, monkeypatch):
    monkeypatch.setenv("MMAI_HUBSPOT_SYNC_TEST", "1")
    mate(client, TRACKING, test=True)
    fake = FakeHubSpot()
    assert run(client, fake)["sent"] == 1 and fake.ops() == ["search", "create"]
    assert_client_rules(fake)


def test_a_row_left_sending_by_an_interrupted_attempt_is_queued_again_after_a_while(client, on):
    mate(client, TRACKING)
    with transaction(client.db):
        client.db.execute("UPDATE hubspot_outbox SET status='sending', attempts=1, updated_at='2020-01-01T00:00:00+00:00'")
    fake = FakeHubSpot()
    assert run(client, fake)["sent"] == 1                                                  # recovered, then sent in the same pass
    o = one(client)
    assert (o["status"], o["attempts"], o["last_error"]) == ("sent", 2, None)


def test_a_recent_sending_row_is_left_alone_and_a_worn_out_one_fails(client, on):
    mate(client, TRACKING, email="s1@example.com", key=MK(1))
    mate(client, TRACKING, email="s2@example.com", key=MK(2))
    with transaction(client.db):
        client.db.execute("UPDATE hubspot_outbox SET status='sending', attempts=1, updated_at=? WHERE id=1", (now_iso(),))   # just claimed by a running pass
        client.db.execute("UPDATE hubspot_outbox SET status='sending', attempts=?, updated_at='2020-01-01T00:00:00+00:00' WHERE id=2", (hubspot.MAX_ATTEMPTS,))
    fake = FakeHubSpot()
    assert run(client, fake) == ZERO and fake.calls == []
    first, second = outbox(client)
    assert first["status"] == "sending"
    assert (second["status"], second["last_error"]) == ("failed", "interrupted on the last attempt")


def test_a_claim_can_be_won_once_only(client, on):
    mate(client, TRACKING)
    oid = one(client)["id"]
    won = hubspot._claim(client.db, oid)
    assert won["status"] == "sending" and won["attempts"] == 1
    assert hubspot._claim(client.db, oid) is None                                          # a second pass loses
    assert hubspot._claim(client.db, 999) is None                                          # a row that is gone cannot be claimed


def test_two_passes_never_send_the_same_row(client, on):
    mate(client, TRACKING)
    entered, release = threading.Event(), threading.Event()
    fake = FakeHubSpot()

    def slow_search(f, payload, path):
        entered.set()
        assert release.wait(15)
        return f._search(payload, path)
    fake.script["search"].append(slow_search)
    results = []
    a = threading.Thread(target=lambda: results.append(run(client, fake)))
    b = threading.Thread(target=lambda: results.append(run(client, fake)))
    a.start()
    assert entered.wait(15)                                                                # pass A holds the row and is inside its HTTP call
    b.start()
    release.set()
    a.join(20)
    b.join(20)
    assert sorted(r["sent"] for r in results) == [0, 1] and fake.ops() == ["search", "create"]
    assert one(client)["attempts"] == 1


# ======================================================================================================== operations and staff
def test_status_lists_counts_and_only_the_rows_that_need_a_person(client, on):
    for i in range(1, 5):
        mate(client, TRACKING, email=f"st{i}@example.com", key=MK(i))
    with transaction(client.db):
        for oid, st in ((1, "queued"), (2, "sending"), (3, "failed"), (4, "sent")):
            client.db.execute("UPDATE hubspot_outbox SET status=?, last_error=? WHERE id=?", (st, "create: HTTP 400 VALIDATION_ERROR" if st == "failed" else None, oid))
    s = hubspot.status(client.db)
    assert s["counts"] == {"queued": 1, "sending": 1, "failed": 1, "sent": 1} and s["mode"] == "on" and s["token_present"] is True
    assert [(r["id"], r["status"]) for r in s["needs_review"]] == [(2, "sending"), (3, "failed")]
    assert set(s["needs_review"][0]) == {"id", "source", "enquiry_id", "status", "attempts", "last_error", "updated_at"}
    blob = json.dumps(s)
    assert "@" not in blob and TOKEN not in blob and GCLID not in blob


def test_the_status_command_prints_counts_and_ids_only(client, on, monkeypatch):
    import os
    mate(client, TRACKING, email="cli1@example.com", key=MK(1))
    mate(client, TRACKING, email="cli2@example.com", key=MK(2))
    with transaction(client.db):
        client.db.execute("UPDATE hubspot_outbox SET status='failed', last_error='create: HTTP 403 MISSING_SCOPES' WHERE id=2")
    env = {**os.environ, "MMAI_SCHEDULER": "0", "MMAI_AI_QUEUE": "0"}
    done = subprocess.run([sys.executable, "-m", "server.hubspot", "status"], cwd=str(APP), env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["mode"] == "on" and out["token_present"] is True and out["counts"] == {"queued": 1, "failed": 1}
    assert out["needs_review"] == [{"id": 2, "source": "matebot", "enquiry_id": 2, "status": "failed", "attempts": 0,
                                    "last_error": "create: HTTP 403 MISSING_SCOPES", "updated_at": out["needs_review"][0]["updated_at"]}]
    assert "@" not in done.stdout and TOKEN not in done.stdout + done.stderr and GCLID not in done.stdout
    bad = subprocess.run([sys.executable, "-m", "server.hubspot", "send-everything"], cwd=str(APP), env=env, capture_output=True, text=True, timeout=120)
    assert bad.returncode != 0 and "usage: python -m server.hubspot status" in bad.stderr


@BOTS
def test_staff_see_the_sync_status_and_the_public_never_does(client, on, bot):
    send, _ = SENDERS[bot]
    r = send(client, TRACKING)
    eid = r.json()["id"]
    path = f"/api/enquiries/{eid}" if bot == "matebot" else f"/api/homebot/enquiries/{eid}"
    seen = client.get(path).json()["hubspot_sync"]
    assert seen["status"] == "queued" and seen["action"] is None and seen["attempts"] == 0
    fake = FakeHubSpot()
    fake.add(EMAIL)
    run(client, fake)
    seen = client.get(path).json()["hubspot_sync"]
    assert set(seen) == {"status", "action", "attempts", "last_error", "note", "updated_at"}
    assert (seen["status"], seen["action"], seen["attempts"], seen["last_error"]) == ("sent", "updated", 1, None)
    assert "hubspot_contact_id" not in seen and EMAIL not in json.dumps(seen)
    assert client.anon.get(path).status_code == 401                                        # staff only
    assert "hubspot" not in r.text.lower() and GCLID not in r.text                          # the public reply says nothing about it
    other = send(client, None, email="plain@example.com", key=MK(7) if bot == "matebot" else HK(7)).json()["id"]
    assert client.get(f"/api/enquiries/{other}" if bot == "matebot" else f"/api/homebot/enquiries/{other}").json()["hubspot_sync"] is None


def test_a_failed_status_lookup_never_breaks_the_staff_page(client, on, monkeypatch):
    eid = mate(client, TRACKING).json()["id"]
    with transaction(client.db):
        client.db.execute("DROP TABLE hubspot_outbox")
    assert hubspot.sync_status(client.db, "matebot", eid) is None
    r = client.get(f"/api/enquiries/{eid}")
    assert r.status_code == 200 and r.json()["hubspot_sync"] is None


# ================================================================ a HubSpot problem can never fail or undo a submission
@BOTS
def test_the_submission_succeeds_when_the_hubspot_module_raises(client, on, monkeypatch, bot):
    send, table = SENDERS[bot]

    def boom(*a, **k):
        raise RuntimeError("hubspot exploded for " + EMAIL)
    monkeypatch.setattr(hubspot, "enqueue_in_transaction", boom)
    r = send(client, TRACKING)
    assert r.status_code == 201, r.text
    assert EMAIL not in r.text and "exploded" not in r.text
    assert client.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1          # the enquiry is saved
    assert outbox(client) == []
    receipts_table = "email_outbox" if bot == "matebot" else "homebot_email_outbox"
    assert client.db.execute(f"SELECT COUNT(*) FROM {receipts_table}").fetchone()[0] == 2  # and the rest of its transaction (the receipts) is intact


@BOTS
@pytest.mark.parametrize("what", ["skip_reason", "initial_status"])
def test_a_fault_inside_the_module_is_swallowed_before_it_reaches_the_submission(client, on, monkeypatch, bot, what):
    send, table = SENDERS[bot]
    monkeypatch.setattr(hubspot, what, Mock(side_effect=ValueError("synthetic fault")))
    assert send(client, TRACKING).status_code == 201
    assert client.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1 and outbox(client) == []


@BOTS
def test_the_submission_succeeds_even_when_the_outbox_table_is_broken(client, on, bot):
    send, table = SENDERS[bot]
    with transaction(client.db):
        client.db.execute("DROP TABLE hubspot_outbox")
    r = send(client, TRACKING)
    assert r.status_code == 201, r.text
    assert client.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    receipts_table = "email_outbox" if bot == "matebot" else "homebot_email_outbox"
    assert client.db.execute(f"SELECT COUNT(*) FROM {receipts_table}").fetchone()[0] == 2


# ===================================================================================================== the source itself
def test_the_module_names_no_other_host_and_never_writes_a_lifecycle_property():
    src = (APP / "server" / "hubspot.py").read_text(encoding="utf-8")
    assert set(re.findall(r"https?://([A-Za-z0-9.-]+)", src)) == {"api.hubapi.com"}
    tree = ast.parse(src)
    docstrings = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant) and isinstance(n.body[0].value.value, str)}
    literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings]
    assert not [s for s in literals if re.search(r"lifecycle|lead_?status|leadstatus", s, re.I)]    # no code path can even name one
    assert not [s for s in literals if re.search(r"gbraid|wbraid", s, re.I)]                       # and the two ids HubSpot has no property for
    assert "self._token" not in src and "self.token" not in src                                     # the token is only ever a local variable


# ============================================================================== the staff card (client/staff.js, run under node)
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="node is not installed")
CARD_DRIVER = r"""
const vm = require('vm');
const ctx = { esc: s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])), fmtDT: s => 'DT:' + s };
vm.createContext(ctx);
vm.runInContext(process.argv[1] + '\nthis.card = adTrackingCard;', ctx);
console.log(JSON.stringify(JSON.parse(process.argv[2]).map(e => ctx.card(e, 'mt'))));
"""


def _cards(enquiries):
    """adTrackingCard() from the real staff.js text (same extraction as tests/test_gads_tracking.py), once per enquiry."""
    staff_js = (APP / "client" / "staff.js").read_text(encoding="utf-8")
    helper = re.search(r"(?s)const AD_TRACKING = .*?\n  \};\n", staff_js).group(0)
    done = subprocess.run([NODE, "-e", CARD_DRIVER, helper, json.dumps(enquiries)], capture_output=True, text=True, timeout=60, check=True)
    return json.loads(done.stdout)


def _sync(**kw):
    return {"status": "queued", "action": None, "attempts": 0, "last_error": None, "note": None, "updated_at": "2026-12-01T01:02:03+00:00", **kw}


@needs_node
def test_the_tracking_card_shows_what_became_of_the_sync_and_nothing_when_there_is_no_row():
    ad = {"gclid": GCLID, "utm_campaign": TRACKING["utm_campaign"]}
    cards = _cards([
        ad,                                                                                              # 0: no sync row
        {**ad, "hubspot_sync": None},                                                                    # 1: explicit null (an enquiry with no ad tracking has none)
        {**ad, "hubspot_sync": _sync(status="sent", action="created")},                                  # 2
        {**ad, "hubspot_sync": _sync(status="sent", action="updated", note=hubspot.DUPLICATE_NOTE)},     # 3
        {**ad, "hubspot_sync": _sync(status="failed", attempts=1, last_error="contact search: HTTP 400 VALIDATION_ERROR")},  # 4
        {**ad, "hubspot_sync": _sync(status="queued", attempts=2, last_error="contact search: HTTP 503")},                   # 5
        {**ad, "hubspot_sync": _sync(status="sending")},                                                 # 6
        {**ad, "hubspot_sync": _sync(status="held", last_error=hubspot.HELD_OFF)},                       # 7
        {**ad, "hubspot_sync": _sync(status="skipped", last_error="enquiry deleted")},                   # 8
        {"first_name": "A", "hubspot_sync": _sync(status="sent", action="created")},                    # 9: the line lives on the tracking card only
    ])
    assert "HubSpot" not in cards[0] and "HubSpot" not in cards[1]
    assert "<dt>HubSpot</dt><dd>Sent · new contact created · DT:2026-12-01T01:02:03+00:00</dd>" in cards[2]
    assert "Sent · existing contact updated · DT:2026-12-01" in cards[3] and hubspot.DUPLICATE_NOTE in cards[3]
    assert "<dd>Failed · contact search: HTTP 400 VALIDATION_ERROR</dd>" in cards[4]
    assert "<dd>Waiting to send · contact search: HTTP 503</dd>" in cards[5]
    assert "<dd>Sending</dd>" in cards[6]
    assert "<dd>Not sent (HubSpot sync was off)</dd>" in cards[7] and hubspot.HELD_OFF not in cards[7]
    assert "<dd>Not sent (nothing to send)</dd>" in cards[8] and "enquiry deleted" not in cards[8]
    assert cards[9] == ""
    for card in cards[2:9]:                                                                              # staff-only, read-only plain text
        assert card.startswith('<div class="card card--tight mt"><h3>Google Ads tracking</h3>') and "<a " not in card and "<input" not in card
        assert card.count("<dt>HubSpot</dt>") == 1


@needs_node
def test_the_tracking_card_escapes_whatever_the_sync_row_holds():
    hostile = "<img src=x onerror=alert(1)>"
    cards = _cards([{"gclid": GCLID, "hubspot_sync": _sync(status="failed", last_error=hostile, note=hostile)},
                    {"gclid": GCLID, "hubspot_sync": _sync(status=hostile)}])
    for card in cards:
        assert "<img" not in card and "&lt;img" in card


def test_only_the_staff_page_knows_about_the_sync():
    staff_js = (APP / "client" / "staff.js").read_text(encoding="utf-8")
    assert staff_js.count("e.hubspot_sync") == 1 and staff_js.count("HUBSPOT_STATE") == 2             # defined once, used once
    assert staff_js.count("adTrackingCard(") == 2                                                      # still the two calls the Google Ads tests pin
    public = [p for root in (APP / "client", APP.parent / "homebot-app") for p in root.rglob("*")
              if p.is_file() and p.suffix in {".js", ".html"} and p.name != "staff.js"]
    assert public and {"tracking.js", "gtm.js", "index.html"} <= {p.name for p in public}
    for p in public:                                                                                   # the public pages carry no HubSpot code or mention
        assert "hubspot" not in p.read_text(encoding="utf-8").lower(), p.name
