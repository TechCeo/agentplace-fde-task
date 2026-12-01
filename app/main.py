"""HTTP API the Agentplace agent calls to submit a booking request.

Status contract (the agent maps each one to what it tells the customer):
  201 created    - written to the external system; safe to confirm the booking request.
  200 duplicate  - this exact request already exists; return the original reference.
  202 pending    - an identical request is being delivered right now.
  422 invalid    - field-level errors; ask the customer only for what is wrong.
  409 conflict   - the Idempotency-Key was already used for a different request.
  503 queued     - external system unavailable after retries; stored and will be retried.
                   The customer must NOT be told it is confirmed.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from dataclasses import asdict

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from .config import Settings
from .delivery import deliver
from .models import SERVICES, ValidationFailed, validate_payload
from .store import KeyConflict, Store
from .upstream import (AirtableUpstream, DownModeUpstream, MockUpstream, Upstream, UpstreamRejected,
                       UpstreamUnavailable)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = {"level": record.levelname, "logger": record.name, "msg": record.getMessage()}
        for k in ("request_id", "attempt", "error", "upstream_id", "status"):
            if hasattr(record, k):
                base[k] = getattr(record, k)
        return json.dumps(base)


def _setup_logging() -> None:
    h = logging.StreamHandler()
    h.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO"))


# A valid request is well under 4 KB (notes are capped at 1000 characters). Anything far larger
# is a bug or abuse, so refuse it before parsing.
MAX_BODY_BYTES = 64 * 1024

MESSAGES = {
    "created": "Your request is saved in our booking system. Reference {rid}. Our team will confirm the visit time by email.",
    "duplicate": "We already have this request. Your reference is {rid}; there is no need to submit it again.",
    "pending": "We are saving this request right now. Your reference is {rid}.",
    "queued": "Our booking system is temporarily unavailable, so your request is saved but NOT yet confirmed. "
              "Reference {rid}. We will retry automatically and email you once it is confirmed.",
    "failed": "We could not save this request. Reference {rid}. A team member will follow up.",
}


def create_app(settings: Settings | None = None, upstream: Upstream | None = None,
               store: Store | None = None, sleep=None) -> FastAPI:
    settings = settings or Settings()
    if upstream is None:
        upstream = AirtableUpstream(settings) if settings.upstream == "airtable" else MockUpstream()
    store = store or Store(settings.db_path)
    wrapped = DownModeUpstream(upstream, settings)
    kwargs = {"sleep": sleep} if sleep else {}
    retry_interval = float(os.getenv("QUEUE_RETRY_INTERVAL_S", "0"))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = threading.Event()
        if retry_interval > 0:
            def loop() -> None:
                while not stop.wait(retry_interval):
                    flush_queue()
            threading.Thread(target=loop, daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="Brightside booking integration", version="1.0.0", lifespan=lifespan)
    app.state.settings, app.state.store, app.state.upstream = settings, store, upstream

    def check_key(x_api_key: str | None) -> None:
        if settings.api_key and x_api_key != settings.api_key:
            raise HTTPException(status_code=401, detail="missing or wrong X-API-Key")

    def body(status: str, rid: str, http: int, **extra) -> JSONResponse:
        return JSONResponse(
            {"status": status, "request_id": rid, "message_for_customer": MESSAGES[status].format(rid=rid), **extra},
            status_code=http,
            headers={"Retry-After": "60"} if status == "queued" else None,
        )

    def flush_queue() -> dict:
        results = {}
        for rid in store.queued_ids():
            if store.take_for_retry(rid):
                row = store.get(rid)
                results[rid] = deliver(row, store, wrapped, settings, **kwargs)
        return results

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "upstream": settings.upstream, "down_mode": settings.down_mode}

    @app.get("/services")
    def services() -> dict:
        return {"services": [asdict(s) for s in SERVICES.values()]}

    @app.post("/requests")
    async def submit(request: Request, x_api_key: str | None = Header(default=None),
                     idempotency_key: str | None = Header(default=None)):
        check_key(x_api_key)
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return JSONResponse({"status": "invalid", "errors": [
                {"field": "body", "message": f"must be at most {MAX_BODY_BYTES // 1024} KB"}],
                "message_for_customer": "That request is too large. Please shorten the notes."}, status_code=413)
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):  # malformed, or nested deep enough to blow the stack
            payload = None
        try:
            req = validate_payload(payload, settings)
        except ValidationFailed as e:
            logging.getLogger("api").info("invalid request", extra={"error": json.dumps(e.errors)})
            return JSONResponse({"status": "invalid", "errors": e.errors,
                                 "message_for_customer": "Some details are missing or need fixing: "
                                 + "; ".join(f"{x['field']} {x['message']}" for x in e.errors) + "."},
                                status_code=422)
        if idempotency_key is not None and not (1 <= len(idempotency_key) <= 200):
            return JSONResponse({"status": "invalid", "errors": [
                {"field": "Idempotency-Key", "message": "must be 1 to 200 characters"}]}, status_code=422)
        # Store + delivery block (SQLite, HTTP, backoff sleeps): run them off the event loop.
        return await run_in_threadpool(process, req, idempotency_key)

    def process(req, idempotency_key: str | None) -> JSONResponse:
        normalized = {"service_id": req.service_id, "name": req.name, "email": req.email, "phone": req.phone,
                      "preferred_time": req.preferred_time.isoformat(), "notes": req.notes}
        try:
            row, is_new = store.claim(req, idempotency_key, normalized)
        except KeyConflict as e:
            return JSONResponse({"status": "conflict", "errors": [
                {"field": "Idempotency-Key", "message": "already used for a different request"}],
                "request_id": str(e)}, status_code=409)

        if not is_new:
            # A retry of a request that never reached the external system: try again now.
            if row.status in ("queued", "failed") and store.take_for_retry(row.request_id):
                status = deliver(store.get(row.request_id), store, wrapped, settings, **kwargs)
                return body(status, row.request_id, {"created": 201, "queued": 503, "failed": 502}[status])
            if row.status == "pending":
                return body("pending", row.request_id, 202)
            return body("duplicate", row.request_id, 200, original_status=row.status)

        # New to this ledger, but the ledger can be younger than the external system (a restart
        # on an ephemeral disk wipes it). If the deterministic Request ID is already there, this
        # is a resubmission: say so honestly instead of answering "created" a second time.
        try:
            existing = wrapped.find("Request ID", row.request_id)
        except (UpstreamUnavailable, UpstreamRejected):
            existing = []  # can't tell; deliver() upserts on Request ID, so still no second row
        if existing:
            store.finish(row.request_id, "created", 0, upstream_id=existing[0]["id"])
            logging.getLogger("api").info("already in upstream", extra={"request_id": row.request_id,
                                                                     "upstream_id": existing[0]["id"]})
            return body("duplicate", row.request_id, 200, original_status="created")

        status = deliver(row, store, wrapped, settings, **kwargs)
        return body(status, row.request_id, {"created": 201, "queued": 503, "failed": 502}[status])

    @app.get("/requests/{request_id}")
    def get_request(request_id: str, x_api_key: str | None = Header(default=None)):
        check_key(x_api_key)
        row = store.get(request_id)
        if not row:
            raise HTTPException(404, "unknown request_id")
        return {"request_id": row.request_id, "status": row.status, "attempts": row.attempts,
                "upstream_id": row.upstream_id, "last_error": row.last_error}

    @app.post("/admin/down-mode")
    def set_down_mode(enabled: bool, x_api_key: str | None = Header(default=None)):
        """Failure-test switch: make the external service look unavailable (503) without touching it."""
        check_key(x_api_key)
        settings.down_mode = enabled
        logging.getLogger("api").warning(f"down mode set to {enabled}")
        return {"down_mode": settings.down_mode}

    @app.get("/admin/upstream-records")
    def upstream_records(field: str, value: str, x_api_key: str | None = Header(default=None)):
        """Read-only view of the external system, for end-to-end tests and support.

        Reads the real upstream directly (ignores down mode) so a test can prove that nothing
        was written during a simulated outage.
        """
        check_key(x_api_key)
        if field not in ("Request ID", "Email"):
            raise HTTPException(422, "field must be 'Request ID' or 'Email'")
        records = upstream.find(field, value)
        return {"count": len(records),
                "records": [{"id": r["id"], "request_id": r["fields"].get("Request ID"),
                             "service_id": r["fields"].get("Service ID"), "phone": r["fields"].get("Phone"),
                             "preferred_time": r["fields"].get("Preferred Time")} for r in records]}

    @app.post("/admin/purge-test-records")
    def purge_test_records(x_api_key: str | None = Header(default=None)):
        """Delete test data: only records whose Email is on example.com, the domain reserved for
        examples and tests (RFC 2606), so a real customer's record can never match. Also forgets
        them in the ledger, so a later identical test starts clean."""
        check_key(x_api_key)
        records = upstream.find_test_records()
        deleted = upstream.delete([r["id"] for r in records]) if records else 0
        rids = [r["fields"].get("Request ID") for r in records if r["fields"].get("Request ID")]
        store.delete(rids)
        logging.getLogger("api").warning(f"purged {deleted} test records")
        return {"deleted": deleted, "request_ids": rids}

    @app.post("/admin/flush-queue")
    def flush(x_api_key: str | None = Header(default=None)):
        check_key(x_api_key)
        return {"results": flush_queue()}

    return app


_setup_logging()
app = create_app() if os.getenv("APP_FACTORY_ONLY") != "1" else None
