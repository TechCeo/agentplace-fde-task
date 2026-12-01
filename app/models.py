"""Request schema, the service catalog, and validation.

Validation runs in code, never only in the agent's prompt. Every rule returns a field-level
error so the agent can ask the customer for exactly what is missing or wrong.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from email_validator import EmailNotValidError, validate_email

from .config import Settings


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    duration_min: int
    price_from_usd: int


# The fictional business: Brightside Home Services. Exactly five services.
SERVICES: dict[str, Service] = {
    s.id: s
    for s in [
        Service("deep-clean", "Deep home cleaning", 180, 220),
        Service("plumbing-repair", "Plumbing repair visit", 90, 120),
        Service("electrical-check", "Electrical safety check", 60, 95),
        Service("hvac-tune-up", "Heating and AC tune-up", 90, 140),
        Service("handyman-hour", "Handyman hour", 60, 75),
    ]
}

REQUIRED_FIELDS = ("service_id", "name", "email", "phone", "preferred_time")
OPTIONAL_FIELDS = ("notes",)
_PHONE_CHARS = re.compile(r"[\s().-]")
_NOTES_ALLOWED_CONTROLS = {"\n", "\r", "\t"}


def _has_hidden_chars(value: str, allowed: set[str] = frozenset()) -> bool:
    """Control and format characters (NUL, newlines, bidi overrides, zero-width) that a person
    cannot see. They corrupt records downstream and can disguise what a name really says."""
    allowed = set(allowed) | {"\u200d"}  # zero-width joiner builds emoji like 👩‍🔧: keep it
    return any(unicodedata.category(ch) in ("Cc", "Cf") and ch not in allowed for ch in value)


@dataclass(frozen=True)
class ValidRequest:
    service_id: str
    name: str
    email: str
    phone: str
    preferred_time: datetime  # timezone-aware, UTC
    notes: str

    def fingerprint_parts(self) -> tuple[str, str, str]:
        """What makes two requests 'the same request' for dedupe: who, what, and when."""
        return (self.service_id, self.email, self.preferred_time.isoformat())


class ValidationFailed(Exception):
    def __init__(self, errors: list[dict[str, str]]):
        super().__init__("validation failed")
        self.errors = errors


def _parse_time(raw: Any, settings: Settings) -> datetime | str:
    if not isinstance(raw, str):
        return "must be an ISO 8601 date-time string, e.g. 2026-12-03T10:00:00-08:00"
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return "must be an ISO 8601 date-time string, e.g. 2026-12-03T10:00:00-08:00"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=settings.timezone)  # a bare time means business-local time
    return dt


def validate_payload(payload: Any, settings: Settings, now: datetime | None = None) -> ValidRequest:
    """Validate and normalize a raw JSON payload, collecting every error rather than the first."""
    now = now or datetime.now(timezone.utc)
    errors: list[dict[str, str]] = []

    def err(field_name: str, message: str) -> None:
        errors.append({"field": field_name, "message": message})

    if not isinstance(payload, dict):
        raise ValidationFailed([{"field": "body", "message": "must be a JSON object"}])

    for f in REQUIRED_FIELDS:
        v = payload.get(f)
        if v is None or (isinstance(v, str) and not v.strip()):
            err(f, "is required")
        elif not isinstance(v, str):
            # str(12345) or str(["a@b.c"]) would slip past the later checks, so demand text.
            err(f, "must be text")
        elif _has_hidden_chars(v):
            err(f, "contains invisible or control characters")
    unknown = sorted(set(payload) - set(REQUIRED_FIELDS) - set(OPTIONAL_FIELDS))
    if unknown:
        err("body", f"unknown fields: {', '.join(unknown)}")

    present = {f for f in REQUIRED_FIELDS if f not in {e["field"] for e in errors}}

    service_id = str(payload.get("service_id", "")).strip().lower()
    if "service_id" in present and service_id not in SERVICES:
        err("service_id", f"is not a service we offer; choose one of: {', '.join(SERVICES)}")

    name = str(payload.get("name", "")).strip()
    if "name" in present and not (2 <= len(name) <= 100):
        err("name", "must be 2 to 100 characters")

    email = ""
    if "email" in present:
        try:
            email = validate_email(str(payload["email"]).strip(), check_deliverability=False).normalized.lower()
        except EmailNotValidError:
            err("email", "is not a valid email address")

    phone = ""
    if "phone" in present:
        raw_phone = _PHONE_CHARS.sub("", str(payload["phone"]))
        digits = raw_phone[1:] if raw_phone.startswith("+") else raw_phone
        # Any script's digits count (a customer may type ٤١٥ or ４１５), but we store ASCII 0-9.
        if digits.isdigit():
            digits = "".join(str(unicodedata.digit(ch, -1)) for ch in digits)
        if not (digits.isascii() and digits.isdigit()) or not (7 <= len(digits) <= 15):
            err("phone", "must be a phone number with 7 to 15 digits, e.g. +1 415 555 0100")
        else:
            phone = "+" + digits if raw_phone.startswith("+") else digits

    preferred: datetime | None = None
    if "preferred_time" in present:
        parsed = _parse_time(payload["preferred_time"], settings)
        if isinstance(parsed, str):
            err("preferred_time", parsed)
        else:
            local = parsed.astimezone(settings.timezone)
            if parsed <= now + timedelta(hours=1):
                err("preferred_time", "must be at least 1 hour in the future")
            elif parsed > now + timedelta(days=settings.max_days_ahead):
                err("preferred_time", f"must be within the next {settings.max_days_ahead} days")
            elif local.weekday() == 6:
                err("preferred_time", "we are closed on Sundays")
            elif not (settings.open_hour <= local.hour < settings.close_hour):
                err(
                    "preferred_time",
                    f"must be between {settings.open_hour}:00 and {settings.close_hour}:00 "
                    f"{settings.timezone.key} time",
                )
            else:
                preferred = parsed.astimezone(timezone.utc).replace(microsecond=0)

    notes = payload.get("notes")
    notes = "" if notes is None else notes
    if not isinstance(notes, str) or len(notes) > 1000:
        err("notes", "must be text of at most 1000 characters")
    elif _has_hidden_chars(notes, _NOTES_ALLOWED_CONTROLS):
        err("notes", "contains invisible or control characters")

    if errors:
        raise ValidationFailed(errors)

    assert preferred is not None
    return ValidRequest(service_id, name, email, phone, preferred, notes.strip())
