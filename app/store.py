"""SQLite ledger of every request: the source of truth for dedupe and delivery state.

Two UNIQUE constraints do the dedupe, so it holds under concurrency without app-level locks:
- fingerprint: same service + email + time is the same request, whatever key the client sent.
- idempotency_key: the same key always maps to the same request.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from .models import ValidRequest

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    request_id        TEXT PRIMARY KEY,
    fingerprint       TEXT NOT NULL UNIQUE,
    idempotency_key   TEXT UNIQUE,
    payload_json      TEXT NOT NULL,
    status            TEXT NOT NULL,      -- pending | created | queued | failed
    upstream_id       TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
"""


def fingerprint(req: ValidRequest) -> str:
    return hashlib.sha256("|".join(req.fingerprint_parts()).encode()).hexdigest()


def request_id_for(fp: str) -> str:
    # Deterministic, so the Airtable upsert key is stable across retries and restarts.
    return "BRS-" + fp[:10].upper()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Row:
    request_id: str
    fingerprint: str
    idempotency_key: str | None
    payload: dict
    status: str
    upstream_id: str | None
    attempts: int
    last_error: str | None


class KeyConflict(Exception):
    """The Idempotency-Key was already used for a different request."""


class Store:
    def __init__(self, path: str):
        self.path = path
        # ":memory:" needs one shared connection; a file DB gets one per call.
        self._shared = sqlite3.connect(path, check_same_thread=False) if path == ":memory:" else None
        self._mem_lock = threading.Lock()
        init = self._shared or sqlite3.connect(path)
        if self._shared is None:
            init.execute("PRAGMA journal_mode=WAL")  # persistent; readers never block the writer
        init.executescript(SCHEMA)  # executescript manages its own transaction
        if init is not self._shared:
            init.close()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """One transaction. BEGIN IMMEDIATE takes the write lock up front, so check-then-insert is atomic."""
        if self._shared is not None:
            with self._mem_lock:
                try:
                    yield self._shared
                    self._shared.commit()
                except BaseException:
                    self._shared.rollback()
                    raise
            return
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        finally:
            c.close()

    @staticmethod
    def _row(r: tuple | None) -> Row | None:
        if r is None:
            return None
        return Row(r[0], r[1], r[2], json.loads(r[3]), r[4], r[5], r[6], r[7])

    _COLS = "request_id, fingerprint, idempotency_key, payload_json, status, upstream_id, attempts, last_error"

    def get(self, request_id: str) -> Row | None:
        with self._conn() as c:
            return self._row(c.execute(f"SELECT {self._COLS} FROM requests WHERE request_id=?", (request_id,)).fetchone())

    def claim(self, req: ValidRequest, idem_key: str | None, payload: dict) -> tuple[Row, bool]:
        """Insert the request if it is new. Returns (row, is_new). Raises KeyConflict on key reuse."""
        fp = fingerprint(req)
        with self._conn() as c:
            if idem_key:
                existing = self._row(
                    c.execute(f"SELECT {self._COLS} FROM requests WHERE idempotency_key=?", (idem_key,)).fetchone()
                )
                if existing and existing.fingerprint != fp:
                    raise KeyConflict(existing.request_id)
            rid = request_id_for(fp)
            try:
                c.execute(
                    "INSERT INTO requests (request_id, fingerprint, idempotency_key, payload_json, status,"
                    " created_at, updated_at) VALUES (?,?,?,?, 'pending', ?, ?)",
                    (rid, fp, idem_key, json.dumps(payload, sort_keys=True), _now(), _now()),
                )
                return self._row(
                    c.execute(f"SELECT {self._COLS} FROM requests WHERE request_id=?", (rid,)).fetchone()
                ), True  # type: ignore[return-value]
            except sqlite3.IntegrityError:
                existing = self._row(
                    c.execute(f"SELECT {self._COLS} FROM requests WHERE fingerprint=?", (fp,)).fetchone()
                )
                if existing is None:  # the key matched a different row between our check and insert
                    raise KeyConflict(idem_key or "")
                return existing, False

    def take_for_retry(self, request_id: str) -> bool:
        """Atomically move a queued/failed request back to pending. Only one caller wins."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE requests SET status='pending', updated_at=? WHERE request_id=? AND status IN ('queued','failed')",
                (_now(), request_id),
            )
            return cur.rowcount == 1

    def finish(self, request_id: str, status: str, attempts: int, upstream_id: str | None = None,
               error: str | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE requests SET status=?, upstream_id=COALESCE(?, upstream_id), attempts=attempts+?,"
                " last_error=?, updated_at=? WHERE request_id=?",
                (status, upstream_id, attempts, error, _now(), request_id),
            )

    def delete(self, request_ids: list[str]) -> int:
        with self._conn() as c:
            return sum(c.execute("DELETE FROM requests WHERE request_id=?", (rid,)).rowcount for rid in request_ids)

    def queued_ids(self) -> list[str]:
        with self._conn() as c:
            return [r[0] for r in c.execute("SELECT request_id FROM requests WHERE status='queued' ORDER BY created_at")]

