"""HubSpot contact sync for enquiries that came from a Google ad (1 December 2026). OFF by default: unless MMAI_HUBSPOT=1 (and a
token is configured) this module makes no HubSpot call, and nothing here changes what a submission does.

What it does
  An enquiry that arrived from a Google ad carries a click id and/or campaign names (server/tracking.py). When such an enquiry is
  saved, ONE outbox row (`hubspot_outbox`) is written in the SAME transaction as the enquiry (enqueue_in_transaction, through the
  existing on_inserted hook), so the enquiry is always saved first and nothing HubSpot does can fail, delay or roll back a
  submission. A background worker (server/notifications.py, queue `hubspot_sync`) later finds the HubSpot contact with the same
  email and writes the ad details to it, or creates the contact. An enquiry WITHOUT ad tracking is never sent: that would start
  ALM's HubSpot workflows for every enquiry.

The client's rules (Matt, Google Ads manager), enforced in code and not only by convention
  1. gclid -> hs_google_click_id    utm_keyword -> search_term    utm_campaign -> campaign    utm_ad_group -> ad_group
     (gbraid and wbraid are not sent: HubSpot has no property for them.)
  2. Each value is written EXACTLY as stored: no case change, no trimming (tracking.py already trimmed it when it was saved).
  3. A property is written only when its value is non-empty. An empty or null value is never sent, so no existing value is cleared.
  4. The contact is matched on email (lower-cased), so an existing contact is updated, never duplicated.
  5. lifecyclestage (or any lifecycle / lead-status property) is NEVER sent: ALM's workflows set those and Google Ads counts the
     changes. Only the names in ALLOWED_PROPERTIES can leave this module: check_properties() refuses any other name, and any
     empty value, before a request body is built.

Which enquiries sync (decided when the enquiry is saved; re-checked when it is sent)
  Only enquiries with a valid email and at least one of gclid / utm_campaign / utm_ad_group / utm_keyword non-empty, on either
  table (MateBot `enquiries`, HomeBot `homebot_enquiries`). TEST enquiries are skipped unless MMAI_HUBSPOT_SYNC_TEST=1 (a
  controlled live test). Anything else gets no row at all.

Outbox row (same conventions as server/receipts.py, homebot_receipts.py and alerts.py)
  UNIQUE(source, enquiry_id), inserted with INSERT OR IGNORE: a replayed submission can never queue a second sync. `source` +
  `enquiry_id` points at one of two tables, so there is no foreign key to cascade from: staff delete, TEST clear and the retention
  purge call forget() next to the enquiry delete, and a sync that finds its enquiry gone marks the row `skipped`.
  Status: queued / sending / sent / failed / held / skipped. With MMAI_HUBSPOT off the row is written `held` (like receipts with mail
  off): enabling HubSpot later NEVER back-fills the enquiries saved while it was off. The row holds ids, state, a short error text
  and a note - no email, name, phone, tracking value or token. Values are read from the enquiry row when the sync runs.

Requests (JSON; https://api.hubapi.com only; `Authorization: Bearer <token>`; redirects are refused)
  search  POST   /crm/v3/objects/contacts/search  {"filterGroups":[{"filters":[{"propertyName":"email","operator":"EQ","value":<email>}]}],
                                                    "properties":["email"],"limit":2}
  update  PATCH  /crm/v3/objects/contacts/{id}    {"properties":{<the non-empty tracking properties, nothing else>}}
  create  POST   /crm/v3/objects/contacts         {"properties":{"email", ["firstname","lastname","phone" when non-empty],
                                                    <the non-empty tracking properties>}}
  Found -> update. Not found -> create. 409 on create (the contact appeared meanwhile) -> search again and update that contact.
  More than one contact has the email -> the first one returned is updated and the row's `note` says so.

Outcomes
  2xx                        sent (action `created` or `updated`)
  429, 5xx, network, timeout retry with back-off (1, 5, 15, 60, 240 minutes; a sane Retry-After is honoured), at most MAX_ATTEMPTS,
                             then failed. A struggling HubSpot is not hammered: the pass stops after the first retryable failure.
  any other 4xx              failed at once with "<step> HTTP <status> <HubSpot error category>"; never retried. 401/403 (token or
                             scope problem) also pause the whole worker for AUTH_PAUSE_S so one bad token cannot fail the queue.
  enquiry deleted            skipped.   nothing left to send (no tracking / invalid email): skipped.   TEST without the switch: held.

Why a retry is safe (including after a timeout that happened AFTER a create was sent)
  Every attempt starts with the email search. If the earlier create did reach HubSpot, the retry finds that contact and only
  updates it; the update writes the same values again. A create that races with another create is refused by HubSpot itself (409,
  email is unique), which is handled by the search-and-update above. So a retry can neither duplicate a contact nor change a value
  a second way. This is why, unlike an email, an attempt whose outcome is unknown is retried instead of parked. A row left in
  `sending` by a restart or crash is re-queued after STALE_SENDING_MIN minutes for the same reason (still bounded by MAX_ATTEMPTS).
  Residual limit: HubSpot's search index can lag a few seconds behind a create; that is the 409 path, retried with back-off.

Configuration (environment; read when used, so they are never cached on an object)
  MMAI_HUBSPOT            0 (default) | 1. The only switch that turns the worker and the sending on.
  HUBSPOT_ACCESS_TOKEN    HubSpot private-app token with crm.objects.contacts.read and crm.objects.contacts.write. A secret: read
                          from the environment at send time, held in no object attribute, never logged, never in error text, never
                          stored. With the switch on and no token nothing is sent and rows stay `queued`.
  MMAI_HUBSPOT_SYNC_TEST  0 (default) | 1: TEST enquiries are synced too (controlled live test only).
  notifications.enabled() (MMAI_NOTIFICATIONS, default MMAI_SCHEDULER) also has to be on for the worker to run.
  urllib honours HTTP_PROXY / HTTPS_PROXY from the environment, as every urllib client does: keep them unset or trusted on the host.

Privacy: logs and the outbox carry ids, states, HTTP statuses and error classes only. Response bodies are never logged or stored;
only HubSpot's own `category` word (a fixed upper-case constant) is kept from an error body.
Testing: the HTTP layer is one injectable callable, `http(method, url, data: bytes, headers: dict, timeout) -> (status, headers,
body)`, so every path above runs offline. CLI: python -m server.hubspot status   (counts and ids only).
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from urllib import error as urlerror
from urllib import request as urlrequest

from .db import assert_not_guarded, now_iso, row, rows, transaction

log = logging.getLogger("mmai.hubspot")

API_BASE = "https://api.hubapi.com"
SEARCH_PATH = "/crm/v3/objects/contacts/search"
CONTACTS_PATH = "/crm/v3/objects/contacts"
TIMEOUT_S = 20.0
MAX_RESPONSE_BYTES = 65536          # error bodies are mostly discarded; cap what is read

MATEBOT, HOMEBOT = "matebot", "homebot"
TABLES = {MATEBOT: "enquiries", HOMEBOT: "homebot_enquiries"}
# enquiry column -> HubSpot contact property (internal names as given by the client, who checked them in ALM's HubSpot).
# gbraid / wbraid are deliberately absent: HubSpot has no property for them.
TRACKING_PROPERTIES = (("gclid", "hs_google_click_id"), ("utm_keyword", "search_term"),
                       ("utm_campaign", "campaign"), ("utm_ad_group", "ad_group"))
TRIGGER_COLUMNS = tuple(col for col, _ in TRACKING_PROPERTIES)   # an enquiry syncs only if one of these has a value
ALLOWED_PROPERTIES = frozenset({"email", "firstname", "lastname", "phone"} | {prop for _, prop in TRACKING_PROPERTIES})
_ROW_COLUMNS = "id, email, is_test, first_name, last_name, phone_code, phone, " + ", ".join(TRIGGER_COLUMNS)

MAX_ATTEMPTS = 5
BACKOFF_MIN = [1, 5, 15, 60, 240]   # minutes before attempts 2..5
STALE_SENDING_MIN = 10              # a `sending` row this old was interrupted (a normal attempt takes seconds)
AUTH_PAUSE_S = 900                  # after a 401/403 the worker leaves the queue alone for this long (or until a restart)
HELD_OFF = "HubSpot sync off (MMAI_HUBSPOT is not 1)"
HELD_TEST = "test enquiry: HubSpot sync of test data is not enabled (MMAI_HUBSPOT_SYNC_TEST)"
DUPLICATE_NOTE = "more than one HubSpot contact has this email; the first one returned was updated"
CONFLICT_NOTE = "the contact was created by another request meanwhile; it was found again and updated"

_TOKEN_OK = re.compile(r"^[\x21-\x7e]{8,1024}$")      # printable ASCII, no whitespace: nothing that could split a header
_CATEGORY = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")      # HubSpot's error `category` is a fixed upper-case constant
_ID = re.compile(r"^[0-9]{1,20}$")                     # HubSpot object ids are numeric
_deliver_lock = threading.Lock()
_auth_pause_until = 0.0                                # time.monotonic() deadline; process memory only, so a restart clears it
_warned: dict = {}


# ---------------------------------------------------------------------------
# failure classes (the worker decides retry vs stop; this module only classifies)


class HubSpotError(Exception):
    """Base. The text is a fixed phrase with a step name, an HTTP status or a class name: never a response body, an address or
    the token."""


class HubSpotConfigError(HubSpotError):
    """Configuration unusable (no token, malformed token, not the HubSpot host); nothing was sent."""


class HubSpotPayloadRefused(HubSpotError, ValueError):
    """A request body that would break one of the client's rules was refused before anything was sent (a property outside the
    allow-list, or an empty value). A programming error: it can only happen if the code above it is changed."""


class HubSpotUnavailable(HubSpotError):
    """429, 5xx, a network failure, a timeout or a response that cannot be read. Retryable (see the module docstring)."""

    def __init__(self, text: str, retry_after: Optional[int] = None):
        super().__init__(text)
        self.retry_after = retry_after


class HubSpotRejected(HubSpotError):
    """HubSpot refused this request (a 4xx other than 409/429, or a redirect). Not retried."""


class HubSpotAuthError(HubSpotRejected):
    """401 / 403: the token is wrong, revoked or missing a scope. Not retried; also pauses the worker."""


class HubSpotConflict(HubSpotError):
    """409 on create: a contact with this email exists (it was created meanwhile)."""


# ---------------------------------------------------------------------------
# configuration


def sync_enabled() -> bool:
    return (os.environ.get("MMAI_HUBSPOT") or "0").strip() == "1"


def mode() -> str:
    """'on' | 'off': the queue switch notifications.queues() reads (an off queue starts no thread and reads no table)."""
    return "on" if sync_enabled() else "off"


def sync_test_allowed() -> bool:
    return (os.environ.get("MMAI_HUBSPOT_SYNC_TEST") or "0").strip() == "1"


def _token() -> str:
    """The secret, read from the environment at the moment of use. Callers keep it in a local variable only."""
    return (os.environ.get("HUBSPOT_ACCESS_TOKEN") or "").strip()


def config_problem() -> Optional[str]:
    """Why a sync cannot proceed (None when it can, and when the switch is off). Names the variable, never its value."""
    if not sync_enabled():
        return None
    token = _token()
    if not token:
        return "HUBSPOT_ACCESS_TOKEN missing"
    if not _TOKEN_OK.match(token):
        return "HUBSPOT_ACCESS_TOKEN malformed"
    return None


# ---------------------------------------------------------------------------
# what is sent: pure functions of one enquiry row


def _email(value) -> Optional[str]:
    """The address to match on: one plain address, lower-cased (the form saves it lower-cased already). None when unusable."""
    from .receipts import valid_email   # local import: this module stays a leaf for the delete paths that import it
    ok = valid_email(value)
    return ok.lower() if ok else None


def _has_value(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _phone(e: dict) -> str:
    """The number as the receipts show it: '<code> <number>', the code dropped for the form's 'Other' option. '' when blank."""
    number = e.get("phone")
    if not _has_value(number):
        return ""
    code = e.get("phone_code")
    code = code.strip() if isinstance(code, str) else ""
    return number if (not code or code.lower() == "other") else f"{code} {number}"


def tracking_properties(e: dict) -> dict:
    """{HubSpot property: value} for the ad columns that have a value. A value is passed through exactly as stored (rules 2 and
    3): only a blank one (empty, whitespace only, not text) is left out."""
    return {prop: e[col] for col, prop in TRACKING_PROPERTIES if _has_value(e.get(col))}


def new_contact_properties(e: dict, email: str) -> dict:
    """The contact details written when the contact does NOT exist yet: email, and name / phone only when non-empty."""
    props = {"email": email}
    for prop, value in (("firstname", e.get("first_name")), ("lastname", e.get("last_name")), ("phone", _phone(e))):
        if _has_value(value):
            props[prop] = value
    return props


def check_properties(props) -> dict:
    """Last line of defence, run on every request body (rules 3 and 5): only names in ALLOWED_PROPERTIES, only non-empty text.
    Returns `props` unchanged. The message never repeats a name or a value."""
    if not isinstance(props, dict) or not props:
        raise HubSpotPayloadRefused("no properties to write")
    for name, value in props.items():
        if name not in ALLOWED_PROPERTIES:
            raise HubSpotPayloadRefused("a property outside the allow-list was refused")
        if not _has_value(value):
            raise HubSpotPayloadRefused("an empty value was refused")
    return props


def skip_reason(e: dict) -> Optional[tuple]:
    """(status, reason) when this enquiry must not be synced, None when it may: 'skipped' = nothing to send, 'held' = TEST data
    while MMAI_HUBSPOT_SYNC_TEST is off. Used both when the enquiry is saved (no row is written) and when the row is sent."""
    if not _email(e.get("email")):
        return "skipped", "no usable email address"
    if not tracking_properties(e):
        return "skipped", "no ad tracking on the enquiry"
    if e.get("is_test") and not sync_test_allowed():
        return "held", HELD_TEST
    return None


def initial_status() -> tuple:
    """Decided when the row is created: nothing is sent while the switch is off, and enabling it later never back-fills."""
    if not sync_enabled():
        return "held", HELD_OFF
    return "queued", None


# ---------------------------------------------------------------------------
# transport


HttpCall = Callable[[str, str, Optional[bytes], dict, float], tuple]


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    """Fail closed on every 3xx: a redirect is never followed, so the bearer token and the contact details can never be re-sent to
    another host. The 3xx surfaces as HTTPError and is classified below."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib hook
        return None


def build_opener() -> urlrequest.OpenerDirector:
    """The opener used for every call: default verified-TLS HTTPS handler, redirects refused."""
    return urlrequest.build_opener(_NoRedirect())


_OPENER = build_opener()


def _default_http(method: str, url: str, data: Optional[bytes], headers: dict, timeout: float, opener: Optional[urlrequest.OpenerDirector] = None) -> tuple:
    """urllib request with verified TLS and redirects refused. Returns (status, lower-cased headers, body) for every 2xx/4xx/5xx;
    raises HubSpotRejected for any 3xx (fail closed) and HubSpotUnavailable for network failures and timeouts."""
    if not url.startswith(API_BASE + "/"):
        raise HubSpotConfigError("requests go to " + API_BASE + " only")
    if method not in ("POST", "PATCH"):
        raise HubSpotConfigError("unsupported method")
    req = urlrequest.Request(url, data=data, headers=headers, method=method)
    try:
        with (opener or _OPENER).open(req, timeout=timeout) as resp:  # noqa: S310 - the one fixed https host, checked above
            if 300 <= resp.status < 400:   # a 3xx that a handler let through: still refused
                raise HubSpotRejected(f"redirect refused: HTTP {resp.status}")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read(MAX_RESPONSE_BYTES)
    except urlerror.HTTPError as e:
        if 300 <= e.code < 400:
            raise HubSpotRejected(f"redirect refused: HTTP {e.code}") from None
        body = b""
        try:
            body = e.read(MAX_RESPONSE_BYTES)
        except Exception:  # noqa: BLE001
            pass
        return e.code, {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}, body
    except (urlerror.URLError, socket.timeout, TimeoutError, OSError) as e:
        raise HubSpotUnavailable(f"network failure: {type(e).__name__}") from None


def _retry_after(headers: dict) -> Optional[int]:
    v = next((val for key, val in (headers or {}).items() if str(key).lower() == "retry-after"), None)
    if v is None:
        return None
    try:
        n = int(str(v).strip())
    except ValueError:
        return None
    return n if 0 <= n <= 86400 else None


def _category(body: bytes) -> str:
    """HubSpot's own error `category` ('VALIDATION_ERROR', 'MISSING_SCOPES', ...) when it is a plain upper-case constant, else ''.
    Nothing else from an error body is read: its message can quote what was sent."""
    try:
        value = json.loads(body.decode("utf-8")).get("category")
    except Exception:  # noqa: BLE001 - not JSON, not an object: no category
        return ""
    return value if isinstance(value, str) and _CATEGORY.match(value) else ""


def _check_status(op: str, status: int, headers: dict, body: bytes, create: bool = False) -> None:
    """Raise the right class for a non-2xx answer; return for 2xx."""
    if 200 <= status < 300:
        return
    if status == 429 or status >= 500:
        raise HubSpotUnavailable(f"{op}: HTTP {status}", _retry_after(headers))
    if status == 409:
        if create:
            raise HubSpotConflict(f"{op}: HTTP 409")
        raise HubSpotUnavailable(f"{op}: HTTP 409")   # a conflict anywhere else is a race: the next attempt starts again with the search
    cat = _category(body)
    detail = f"{op}: HTTP {status}" + (f" {cat}" if cat else "")
    if status in (401, 403):
        raise HubSpotAuthError(detail)
    raise HubSpotRejected(detail)


def _json_object(body: bytes, op: str) -> dict:
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise HubSpotUnavailable(f"{op}: unreadable response") from None
    if not isinstance(data, dict):
        raise HubSpotUnavailable(f"{op}: unreadable response")
    return data


def _object_id(value, op: str) -> str:
    """A HubSpot object id (numeric text) - it goes into a URL path, so nothing else is accepted."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not (isinstance(value, str) and _ID.match(value)):
        raise HubSpotUnavailable(f"{op}: unreadable response")
    return value


class HubSpotClient:
    """Three calls and nothing else: search by email, update, create. `http` is injectable for tests."""

    def __init__(self, http: Optional[HttpCall] = None):
        self._http = http or _default_http

    def _call(self, op: str, method: str, path: str, payload: dict) -> tuple:
        token = _token()   # read now, held in this local variable only
        if not token or not _TOKEN_OK.match(token):
            raise HubSpotConfigError("HUBSPOT_ACCESS_TOKEN missing or malformed")
        data = json.dumps(payload).encode("utf-8")
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "application/json"}
        try:
            return self._http(method, API_BASE + path, data, headers, TIMEOUT_S)
        except HubSpotError:
            raise
        except (urlerror.URLError, socket.timeout, TimeoutError, OSError) as e:   # a transport that did not classify its own failure
            raise HubSpotUnavailable(f"{op}: network failure ({type(e).__name__})") from None

    def find(self, email: str) -> list:
        """Ids of the contacts whose email equals `email` (at most 2: the second only tells us there is a duplicate)."""
        payload = {"filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}],
                   "properties": ["email"], "limit": 2}
        status, headers, body = self._call("search", "POST", SEARCH_PATH, payload)
        _check_status("search", status, headers, body)
        results = _json_object(body, "search").get("results")
        if not isinstance(results, list):
            raise HubSpotUnavailable("search: unreadable response")
        return [_object_id(r.get("id") if isinstance(r, dict) else None, "search") for r in results[:2]]

    def update(self, contact_id: str, props: dict) -> None:
        check_properties(props)
        status, headers, body = self._call("update", "PATCH", f"{CONTACTS_PATH}/{_object_id(contact_id, 'update')}", {"properties": props})
        _check_status("update", status, headers, body)

    def create(self, props: dict) -> str:
        check_properties(props)
        status, headers, body = self._call("create", "POST", CONTACTS_PATH, {"properties": props})
        _check_status("create", status, headers, body, create=True)
        return _object_id(_json_object(body, "create").get("id"), "create")


def sync_contact(client: HubSpotClient, email: str, new_props: dict, tracking: dict) -> tuple:
    """Find the contact by email, then update it with the tracking properties - or create it. Returns (contact id,
    'created' | 'updated', note or None). Raises HubSpotUnavailable (retry) or HubSpotRejected / HubSpotAuthError (stop)."""
    ids = client.find(email)
    if ids:
        client.update(ids[0], tracking)
        return ids[0], "updated", (DUPLICATE_NOTE if len(ids) > 1 else None)
    try:
        return client.create({**new_props, **tracking}), "created", None
    except HubSpotConflict:
        ids = client.find(email)   # created meanwhile (409): search again and update that contact
        if not ids:
            raise HubSpotUnavailable("create: HTTP 409 but the contact is not visible to search yet") from None
        client.update(ids[0], tracking)
        return ids[0], "updated", CONFLICT_NOTE + ("; " + DUPLICATE_NOTE if len(ids) > 1 else "")


# ---------------------------------------------------------------------------
# outbox


def enqueue_in_transaction(c, source: str, enquiry_id: int) -> Optional[str]:
    """Runs INSIDE the enquiry's transaction (through create_enquiry / homebot.create `on_inserted`): no commit, no rollback here.
    Writes one outbox row when the enquiry qualifies (see the module docstring) and returns its status, else None. INSERT OR IGNORE
    keeps one row per enquiry if the hook ever runs twice. Never raises: a HubSpot problem must not fail or undo a submission."""
    try:
        e = row(c.execute(f"SELECT {_ROW_COLUMNS} FROM {TABLES[source]} WHERE id=?", (enquiry_id,)))
        if not e or skip_reason(e):
            return None
        status, why = initial_status()
        now = now_iso()
        c.execute("INSERT OR IGNORE INTO hubspot_outbox(source, enquiry_id, status, attempts, last_error, created_at, updated_at) "
                  "VALUES (?,?,?,0,?,?,?)", (source, int(enquiry_id), status, why, now, now))
        return status
    except Exception as ex:  # noqa: BLE001
        log.warning("hubspot enqueue skipped source=%s enquiry=%s error=%s", source, enquiry_id, type(ex).__name__)
        return None


def forget(c, source: str, ids) -> int:
    """Delete the sync rows of enquiries that are being deleted (staff delete, TEST clear, retention purge). Commit-free: it runs
    inside the caller's transaction or retention guard, next to the enquiry delete. Returns the number of rows removed."""
    ids = [int(i) for i in ids]
    removed = 0
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        removed += c.execute(f"DELETE FROM hubspot_outbox WHERE source=? AND enquiry_id IN ({','.join('?' * len(chunk))})", [source, *chunk]).rowcount
    return removed


def sync_status(c, source: str, enquiry_id: int) -> Optional[dict]:
    """What staff see for one enquiry (status, action, attempts, short error, note, time), or None when it has no row. Never raises."""
    try:
        with c._mmai_lock:
            return row(c.execute("SELECT status, action, attempts, last_error, note, updated_at FROM hubspot_outbox "
                                 "WHERE source=? AND enquiry_id=?", (source, int(enquiry_id))))
    except Exception as ex:  # noqa: BLE001
        log.warning("hubspot status unavailable source=%s enquiry=%s error=%s", source, enquiry_id, type(ex).__name__)
        return None


def _backoff(attempts: int, retry_after: Optional[int] = None, now: Optional[datetime] = None) -> str:
    mins = BACKOFF_MIN[min(max(attempts - 1, 0), len(BACKOFF_MIN) - 1)]
    wait = max(mins * 60, retry_after or 0)
    return ((now or datetime.now(timezone.utc)) + timedelta(seconds=wait)).replace(microsecond=0).isoformat()


def _set(c, oid: int, **cols) -> None:
    cols["updated_at"] = now_iso()
    with transaction(c):
        c.execute(f"UPDATE hubspot_outbox SET {', '.join(k + '=?' for k in cols)} WHERE id=?", [*cols.values(), oid])


def _warn_config(problem: str) -> None:
    """The worker polls every second: say it once per ten minutes, not once per second."""
    t = time.monotonic()
    if t - _warned.get(problem, -3600.0) >= 600:
        _warned[problem] = t
        log.warning("hubspot sync not attempted: %s", problem)


def _claim(c, oid: int) -> Optional[dict]:
    """queued -> sending in its own committed transaction, BEFORE any network call: the one atomic step, so only one caller can win
    a row (the others get None). The claimed row is read in the same locked block."""
    with transaction(c):
        cur = c.execute("UPDATE hubspot_outbox SET status='sending', attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'", (now_iso(), oid))
        return row(c.execute("SELECT * FROM hubspot_outbox WHERE id=?", (oid,))) if cur.rowcount == 1 else None


def _recover_interrupted(c, now: str) -> int:
    """A row still `sending` after STALE_SENDING_MIN minutes was interrupted (restart or crash between the claim and the answer).
    The sync is safe to repeat (see the module docstring), so it is queued again - or failed when its attempts are used up.
    Returns the number queued again."""
    cutoff = (datetime.fromisoformat(now) - timedelta(minutes=STALE_SENDING_MIN)).replace(microsecond=0).isoformat()
    when = now_iso()
    with transaction(c):
        failed = c.execute("UPDATE hubspot_outbox SET status='failed', last_error=?, updated_at=? "
                           "WHERE status='sending' AND updated_at<? AND attempts>=?",
                           ("interrupted on the last attempt", when, cutoff, MAX_ATTEMPTS)).rowcount
        queued = c.execute("UPDATE hubspot_outbox SET status='queued', last_error=?, next_attempt_at=NULL, updated_at=? "
                           "WHERE status='sending' AND updated_at<? AND attempts<?",
                           ("interrupted; queued again", when, cutoff, MAX_ATTEMPTS)).rowcount
    if failed or queued:
        log.info("hubspot sync interrupted rows: queued again=%s failed=%s", queued, failed)
    return queued


def _sync_row(c, client: HubSpotClient, ob: dict, counts: dict) -> bool:
    """Send one claimed row. Returns False when the pass should stop (HubSpot is struggling, or refused the token)."""
    global _auth_pause_until
    oid, attempts = ob["id"], ob["attempts"]   # attempts already counts this one (the claim incremented it)
    table = TABLES.get(ob["source"])
    if table is None:
        _set(c, oid, status="failed", last_error="unknown source")
        counts["failed"] += 1
        return True
    with c._mmai_lock:
        e = row(c.execute(f"SELECT {_ROW_COLUMNS} FROM {table} WHERE id=?", (ob["enquiry_id"],)))
    if not e:   # deleted after the row was queued (the delete paths remove the row too; this covers a delete that bypassed them)
        _set(c, oid, status="skipped", last_error="enquiry no longer exists")
        counts["skipped"] += 1
        return True
    stop = skip_reason(e)   # the same test as when it was saved, on what the enquiry says NOW
    if stop:
        _set(c, oid, status=stop[0], last_error=stop[1])
        counts[stop[0]] += 1
        return True
    email = _email(e.get("email"))
    try:
        cid, action, note = sync_contact(client, email, new_contact_properties(e, email), tracking_properties(e))
    except HubSpotUnavailable as ex:
        err = str(ex)[:150]
        if attempts >= MAX_ATTEMPTS:
            _set(c, oid, status="failed", last_error=f"{err} (gave up after {attempts} attempts)")
            counts["failed"] += 1
            log.warning("hubspot sync failed permanently outbox=%s source=%s enquiry=%s error=%s", oid, ob["source"], ob["enquiry_id"], err)
        else:
            _set(c, oid, status="queued", last_error=err, next_attempt_at=_backoff(attempts, ex.retry_after))
            counts["retry"] += 1
            log.info("hubspot sync retry scheduled outbox=%s attempt=%s error=%s", oid, attempts, err)
        return False
    except HubSpotRejected as ex:
        _set(c, oid, status="failed", last_error=str(ex)[:150])
        counts["failed"] += 1
        log.warning("hubspot sync refused, not retried outbox=%s source=%s enquiry=%s error=%s", oid, ob["source"], ob["enquiry_id"], ex)
        if isinstance(ex, HubSpotAuthError):
            _auth_pause_until = time.monotonic() + AUTH_PAUSE_S
            log.warning("hubspot sync paused for %s seconds: the token was refused", AUTH_PAUSE_S)
            return False
        return True
    except Exception as ex:  # noqa: BLE001 - configuration or a bug: not retried blindly, left for a person; class name only
        _set(c, oid, status="failed", last_error=type(ex).__name__)
        counts["failed"] += 1
        log.warning("hubspot sync error outbox=%s source=%s enquiry=%s error=%s", oid, ob["source"], ob["enquiry_id"], type(ex).__name__)
        return True
    # The contact is written. Saving the result is outside the try above: a database fault here is not a HubSpot failure (the row
    # stays `sending` and is queued again later; repeating the sync is safe).
    _set(c, oid, status="sent", action=action, hubspot_contact_id=cid, note=note, last_error=None, next_attempt_at=None)
    counts["sent"] += 1
    log.info("hubspot sync sent outbox=%s source=%s enquiry=%s action=%s", oid, ob["source"], ob["enquiry_id"], action)
    return True


def deliver_pending(c, http: Optional[HttpCall] = None, limit: int = 25, now: Optional[str] = None) -> dict:
    """Send due `queued` rows, one at a time, OUTSIDE any database transaction: each row is claimed first (queued -> sending, in its
    own committed transaction), so two passes can never send the same row. Returns counts. Does nothing - no database read, no
    HTTP - unless MMAI_HUBSPOT=1 and the token is present (rows stay `queued`)."""
    counts = {"sent": 0, "retry": 0, "failed": 0, "held": 0, "skipped": 0}
    if not sync_enabled():   # off wins, even when a caller hands in an `http`
        return counts
    problem = config_problem()
    if problem:
        _warn_config(problem)
        return counts
    if time.monotonic() < _auth_pause_until:
        _warn_config("paused: HubSpot refused the token (401/403)")
        return counts
    assert_not_guarded(c, "HubSpot sync")
    now = now or now_iso()
    client = HubSpotClient(http)
    with _deliver_lock:
        _recover_interrupted(c, now)
        with c._mmai_lock:
            due = rows(c.execute("SELECT id FROM hubspot_outbox WHERE status='queued' AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                                 "ORDER BY id LIMIT ?", (now, limit)))
        for d in due:
            ob = _claim(c, d["id"])
            if ob is None:   # another pass claimed it, or it was deleted with its enquiry
                counts["skipped"] += 1
                continue
            if not _sync_row(c, client, ob, counts):
                break
    return counts


def status(c) -> dict:
    """Operational view: counts and ids only. No email, name, phone, tracking value or token."""
    with c._mmai_lock:
        counts = {r["status"]: r["n"] for r in rows(c.execute("SELECT status, COUNT(*) AS n FROM hubspot_outbox GROUP BY status"))}
        review = rows(c.execute("SELECT id, source, enquiry_id, status, attempts, last_error, updated_at FROM hubspot_outbox "
                                "WHERE status IN ('sending','failed') ORDER BY id"))
    return {"mode": mode(), "sync_test": sync_test_allowed(), "token_present": bool(_token()), "config_problem": config_problem(),
            "counts": counts, "needs_review": review}


if __name__ == "__main__":   # ops: python -m server.hubspot status
    import sys
    from . import db
    if sys.argv[1:] not in ([], ["status"]):
        raise SystemExit("usage: python -m server.hubspot status")
    connection = db.connect()
    db.init_schema(connection)
    print(json.dumps(status(connection), sort_keys=True))
