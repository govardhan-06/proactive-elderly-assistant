"""The only place business time comes from. Call it as `clock.now()` so tests can move it."""

from datetime import UTC, datetime, timedelta

from app.config import settings


def now() -> datetime:
    return datetime.now(UTC) + timedelta(hours=settings.clock_offset_hours)
