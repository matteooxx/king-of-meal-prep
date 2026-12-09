"""The household's clock: what day it is where the household lives.

Every "what day is it" question (expiry buckets, the shopping window, the
planner's rotation, default dates) goes through this module, so the app
answers it the same way everywhere. The day is the date in the `timezone`
setting; a missing or invalid zone falls back to Europe/Dublin, the seeded
default (`db.KV_DEFAULTS`).

Timestamps (created_at, cooked_at, ...) stay UTC ISO strings and do not use
this module. Tests patch `_utcnow` to move the clock.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import settings as app_settings

FALLBACK_TIMEZONE = "Europe/Dublin"


def _utcnow() -> datetime:
    """The current instant, timezone-aware UTC. The one place to patch."""
    return datetime.now(timezone.utc)


def zone() -> ZoneInfo:
    """The household zone from settings, or Europe/Dublin."""
    name = app_settings.kv_get("timezone")
    if isinstance(name, str) and name.strip():
        try:
            return ZoneInfo(name.strip())
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    return ZoneInfo(FALLBACK_TIMEZONE)


def now() -> datetime:
    """The current instant in the household zone."""
    return _utcnow().astimezone(zone())


def today() -> date:
    """The household's current date."""
    return now().date()


def today_iso() -> str:
    return today().isoformat()


def date_of(instant: datetime | str, tz: ZoneInfo | None = None) -> date:
    """The household date of an instant (a datetime or an ISO string).
    A naive value is read as UTC, as the app stores timestamps in UTC.
    Pass `tz` (from `zone()`) to skip the settings read in a loop."""
    if isinstance(instant, str):
        instant = datetime.fromisoformat(instant)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(tz or zone()).date()


def start_of_day_utc(day: date) -> datetime:
    """The UTC instant at which the household day `day` begins."""
    return datetime.combine(day, time.min, tzinfo=zone()).astimezone(
        timezone.utc
    )
