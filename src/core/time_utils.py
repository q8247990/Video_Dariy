"""Shared datetime normalisation helpers."""

from __future__ import annotations

from datetime import datetime, timezone


def _as_utc(value: datetime) -> datetime:
    """Return ``value`` as a timezone-aware UTC datetime.

    Naive datetimes (produced by engines that omit ``tzinfo``) are tagged
    as UTC; already-aware values are returned unchanged.
    """
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
