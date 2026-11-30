"""Behavioural contract for the ``as_utc`` helper.

The historical shim-identity / public-name assertions were removed as tautological
(import identity tests Python itself); what remains pins the actual time-zone
behaviour of ``as_utc``.
"""

from datetime import datetime, timezone

from src.core.time_utils import as_utc


def test_as_utc_tags_naive_and_preserves_aware() -> None:
    naive = datetime(2026, 11, 27, 10, 30, 0)
    aware = datetime(2026, 11, 27, 10, 30, 0, tzinfo=timezone.utc)

    assert as_utc(naive) == naive.replace(tzinfo=timezone.utc)
    assert as_utc(aware) is aware
