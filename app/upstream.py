"""Clients for the external system (Airtable) plus an in-memory mock with the same behavior.

Both upsert on the "Request ID" field. That is the second line of defense against duplicates:
if a write succeeds but the response is lost (timeout), the retry updates the same record
instead of creating a new one.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Protocol

import httpx

from .config import Settings


class UpstreamUnavailable(Exception):
    """Transient: timeout, connection error, 429 or 5xx. Safe to retry."""


class UpstreamRejected(Exception):
    """Permanent: a 4xx other than 429. Retrying will not help."""


class Upstream(Protocol):
    def upsert(self, fields: dict) -> str:
        """Create or update the record keyed by fields['Request ID']; return the upstream record id."""
        ...

    def find(self, field: str, value: str) -> list[dict]:
        """Records whose `field` equals `value`, as [{"id": ..., "fields": {...}}]. Read-only."""
        ...


def _formula_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class AirtableUpstream:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        if not (settings.airtable_token and settings.airtable_base_id):
            raise RuntimeError("UPSTREAM=airtable needs AIRTABLE_TOKEN and AIRTABLE_BASE_ID")
        self.settings = settings
        self.url = f"https://api.airtable.com/v0/{settings.airtable_base_id}/{settings.airtable_table}"
        self.client = client or httpx.Client(timeout=settings.upstream_timeout_s)

    def upsert(self, fields: dict) -> str:
        body = {
            "performUpsert": {"fieldsToMergeOn": ["Request ID"]},
            "records": [{"fields": fields}],
            "typecast": True,
        }
        try:
            r = self.client.patch(
                self.url, json=body, headers={"Authorization": f"Bearer {self.settings.airtable_token}"}
            )
        except httpx.TransportError as e:  # timeouts, DNS, connection resets
            raise UpstreamUnavailable(f"{type(e).__name__}: {e}") from e
        if r.status_code == 429 or r.status_code >= 500:
            raise UpstreamUnavailable(f"Airtable HTTP {r.status_code}")
        if r.status_code >= 400:
            raise UpstreamRejected(f"Airtable HTTP {r.status_code}: {r.text[:300]}")
        return r.json()["records"][0]["id"]

    def find(self, field: str, value: str) -> list[dict]:
        formula = "{" + field + "}=" + _formula_string(value)
        out: list[dict] = []
        params: dict = {"filterByFormula": formula, "pageSize": 100}
        while True:
            try:
                r = self.client.get(self.url, params=params,
                                    headers={"Authorization": f"Bearer {self.settings.airtable_token}"})
            except httpx.TransportError as e:
                raise UpstreamUnavailable(f"{type(e).__name__}: {e}") from e
            if r.status_code == 429 or r.status_code >= 500:
                raise UpstreamUnavailable(f"Airtable HTTP {r.status_code}")
            if r.status_code >= 400:
                raise UpstreamRejected(f"Airtable HTTP {r.status_code}: {r.text[:300]}")
            data = r.json()
            out += [{"id": rec["id"], "fields": rec.get("fields", {})} for rec in data.get("records", [])]
            if not data.get("offset"):
                return out
            params["offset"] = data["offset"]


class MockUpstream:
    """Behaves like Airtable's upsert, in memory. Lets reviewers run everything without an account.

    fail_next / lose_response_next let tests inject transient failures deterministically.
    """

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}  # Request ID -> {"id": ..., "fields": ...}
        self.calls = 0
        self.fail_next = 0
        self.lose_response_next = 0
        self.delay_s = 0.0  # widen race windows in concurrency tests
        self._lock = threading.Lock()

    def upsert(self, fields: dict) -> str:
        if self.delay_s:
            time.sleep(self.delay_s)
        with self._lock:
            self.calls += 1
            if self.fail_next > 0:
                self.fail_next -= 1
                raise UpstreamUnavailable("mock HTTP 503")
            key = fields["Request ID"]
            rec = self.records.get(key) or {"id": "rec" + uuid.uuid4().hex[:14]}
            rec["fields"] = dict(fields)
            self.records[key] = rec
            if self.lose_response_next > 0:  # the write landed but the caller never hears back
                self.lose_response_next -= 1
                raise UpstreamUnavailable("mock ReadTimeout after write")
            return rec["id"]

    def find(self, field: str, value: str) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.records.values() if r["fields"].get(field) == value]


class DownModeUpstream:
    """Wraps any upstream. While settings.down_mode is on, every call fails like a 503."""

    def __init__(self, inner: Upstream, settings: Settings):
        self.inner, self.settings = inner, settings

    def upsert(self, fields: dict) -> str:
        if self.settings.down_mode:
            raise UpstreamUnavailable("down mode: simulated HTTP 503 from external service")
        return self.inner.upsert(fields)

    def find(self, field: str, value: str) -> list[dict]:
        if self.settings.down_mode:
            raise UpstreamUnavailable("down mode: simulated HTTP 503 from external service")
        return self.inner.find(field, value)
