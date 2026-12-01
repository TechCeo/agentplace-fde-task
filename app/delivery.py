"""Deliver a stored request to the external system with bounded retries."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable

from .config import Settings
from .models import SERVICES
from .store import Row, Store
from .upstream import Upstream, UpstreamRejected, UpstreamUnavailable

log = logging.getLogger("delivery")


def airtable_fields(row: Row) -> dict:
    p = row.payload
    svc = SERVICES[p["service_id"]]
    return {
        "Request ID": row.request_id,
        "Service": svc.name,
        "Service ID": svc.id,
        "Name": p["name"],
        "Email": p["email"],
        "Phone": p["phone"],
        "Preferred Time": p["preferred_time"],
        "Notes": p.get("notes", ""),
        "Source": "agentplace-agent",
    }


def deliver(row: Row, store: Store, upstream: Upstream, settings: Settings,
            sleep: Callable[[float], None] = time.sleep) -> str:
    """Try up to N times with exponential backoff and jitter. Returns the final status."""
    fields = airtable_fields(row)
    last_error = ""
    for attempt in range(1, settings.upstream_max_attempts + 1):
        try:
            upstream_id = upstream.upsert(fields)
        except UpstreamRejected as e:
            store.finish(row.request_id, "failed", attempt, error=str(e))
            log.error("upstream rejected", extra={"request_id": row.request_id, "attempt": attempt, "error": str(e)})
            return "failed"
        except UpstreamUnavailable as e:
            last_error = str(e)
            log.warning("upstream unavailable", extra={"request_id": row.request_id, "attempt": attempt, "error": last_error})
            if attempt < settings.upstream_max_attempts:
                sleep(settings.backoff_base_s * 2 ** (attempt - 1) * (0.5 + random.random()))
            continue
        store.finish(row.request_id, "created", attempt, upstream_id=upstream_id)
        log.info("created upstream", extra={"request_id": row.request_id, "attempt": attempt, "upstream_id": upstream_id})
        return "created"
    store.finish(row.request_id, "queued", settings.upstream_max_attempts, error=last_error)
    log.warning("queued for later delivery", extra={"request_id": row.request_id})
    return "queued"
