"""Bounded outbox dispatch independent of slow hourly matching.

One consumer per outbox keeps a slow sender from blocking the other queues.
Normal configured delivery is checked every second, including after restart.
No new events are produced, held rows are never released, and ambiguous sending
rows require manual investigation rather than automatic resend.

The HubSpot contact sync (server/hubspot.py) is a fourth queue, off unless MMAI_HUBSPOT=1. Unlike an email, its send can be
repeated safely, so an interrupted `sending` row is re-queued after a while instead of waiting for a person.
"""
from __future__ import annotations

import logging
import os
import threading

from . import alerts, homebot_receipts, hubspot, receipts
from .db import assert_not_guarded

log = logging.getLogger(__name__)
_threads = {}
_start_lock = threading.Lock()
_stop = threading.Event()
INTERVAL_S = 1
LIMIT = 25


def enabled():
    return os.environ.get("MMAI_NOTIFICATIONS", os.environ.get("MMAI_SCHEDULER", "1")) == "1"


def queue_enabled(name):
    """The three email/alert queues follow MMAI_NOTIFICATIONS (default MMAI_SCHEDULER). The HubSpot sync queue is controlled
    only by its own switch MMAI_HUBSPOT (hubspot.mode()), so it can run while email stays off."""
    return name == "hubspot_sync" or enabled()


def queues():
    return {"matebot_receipts": (receipts.mail_mode, receipts.deliver_pending),
            "homebot_receipts": (receipts.mail_mode, homebot_receipts.deliver_pending),
            "internal_alerts": (alerts.alert_mode, alerts.deliver_pending),
            "hubspot_sync": (hubspot.mode, hubspot.deliver_pending)}


def dispatch_once(c, name):
    mode, deliver = queues()[name]
    if not queue_enabled(name) or mode() == "off":
        return None  # no database reads, threads or transport construction while disabled
    assert_not_guarded(c, "notification dispatch")
    return deliver(c, limit=LIMIT)


def _loop(c, name):
    while not _stop.is_set():
        try:
            dispatch_once(c, name)
        except Exception as ex:
            log.warning("notification pass failed queue=%s error=%s", name, type(ex).__name__)
        _stop.wait(INTERVAL_S)


def start(c):
    with _start_lock:
        for name, (mode, _) in queues().items():
            if not queue_enabled(name) or mode() == "off" or (name in _threads and _threads[name].is_alive()):
                continue
            worker = threading.Thread(target=_loop, args=(c, name), daemon=True, name=f"mmai-{name}")
            _threads[name] = worker
            worker.start()
        return list(_threads.values())
