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

    def find_test_records(self) -> list[dict]:
        """Records whose Email is on the reserved test domain example.com (RFC 2606)."""
        ...

    def delete(self, record_ids: list[str]) -> int:
        """Delete records by upstream id; return how many were deleted."""
        ...


TEST_EMAIL_DOMAIN = "@example.com"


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
        return self._select("{" + field + "}=" + _formula_string(value))

    def find_test_records(self) -> list[dict]:
        n = len(TEST_EMAIL_DOMAIN)
        return self._select(f"RIGHT(LOWER({{Email}}), {n})=" + _formula_string(TEST_EMAIL_DOMAIN))

    def _check(self, r: httpx.Response) -> None:
        if r.status_code == 429 or r.status_code >= 500:
            raise UpstreamUnavailable(f"Airtable HTTP {r.status_code}")
        if r.status_code >= 400:
            raise UpstreamRejected(f"Airtable HTTP {r.status_code}: {r.text[:300]}")

    def delete(self, record_ids: list[str]) -> int:
        deleted = 0
        for i in range(0, len(record_ids), 10):  # Airtable deletes at most 10 records per call
            try:
                r = self.client.delete(self.url, params=[("records[]", rid) for rid in record_ids[i:i + 10]],
                                       headers={"Authorization": f"Bearer {self.settings.airtable_token}"})
            except httpx.TransportError as e:
                raise UpstreamUnavailable(f"{type(e).__name__}: {e}") from e
            self._check(r)
            deleted += sum(1 for rec in r.json().get("records", []) if rec.get("deleted"))
        return deleted

    def _select(self, formula: str) -> list[dict]:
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

    def find_test_records(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.records.values()
                    if str(r["fields"].get("Email", "")).lower().endswith(TEST_EMAIL_DOMAIN)]

    def delete(self, record_ids: list[str]) -> int:
        with self._lock:
            doomed = [k for k, r in self.records.items() if r["id"] in set(record_ids)]
            for k in doomed:
                del self.records[k]
            return len(doomed)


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

    def find_test_records(self) -> list[dict]:
        return self.inner.find_test_records()  # admin cleanup, not customer traffic

    def delete(self, record_ids: list[str]) -> int:
        return self.inner.delete(record_ids)
