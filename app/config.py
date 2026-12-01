"""Runtime configuration, read once from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # Shared secret the Agentplace agent sends as X-API-Key. Empty disables auth (local dev only).
    api_key: str = field(default_factory=lambda: os.getenv("API_KEY", ""))

    # "airtable" talks to the real Airtable API, "mock" keeps records in memory (no account needed).
    upstream: str = field(default_factory=lambda: os.getenv("UPSTREAM", "mock"))
    airtable_token: str = field(default_factory=lambda: os.getenv("AIRTABLE_TOKEN", ""))
    airtable_base_id: str = field(default_factory=lambda: os.getenv("AIRTABLE_BASE_ID", ""))
    airtable_table: str = field(default_factory=lambda: os.getenv("AIRTABLE_TABLE", "Requests"))

    # Failure-test switch: when true, every upstream call fails with 503 as if Airtable were down.
    down_mode: bool = field(default_factory=lambda: _bool("DOWN_MODE"))

    upstream_timeout_s: float = field(default_factory=lambda: float(os.getenv("UPSTREAM_TIMEOUT_S", "5")))
    upstream_max_attempts: int = field(default_factory=lambda: int(os.getenv("UPSTREAM_MAX_ATTEMPTS", "3")))
    backoff_base_s: float = field(default_factory=lambda: float(os.getenv("BACKOFF_BASE_S", "0.5")))

    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "requests.db"))

    # Business rules for the fictional company.
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo(os.getenv("BUSINESS_TZ", "America/Los_Angeles")))
    open_hour: int = field(default_factory=lambda: int(os.getenv("OPEN_HOUR", "8")))
    close_hour: int = field(default_factory=lambda: int(os.getenv("CLOSE_HOUR", "18")))
    max_days_ahead: int = field(default_factory=lambda: int(os.getenv("MAX_DAYS_AHEAD", "90")))
