"""Shared datetime normalisation helpers."""

from __future__ import annotations

from datetime import datetime, timezone


def as_utc(value: datetime) -> datetime:
    """Return ``value`` as a timezone-aware UTC datetime.

    Naive datetimes (produced by engines that omit ``tzinfo``) are tagged
    as UTC; already-aware values are returned unchanged.

    Public helper; ``_as_utc`` remains as a backwards-compatible alias.
    """
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


_as_utc = as_utc
