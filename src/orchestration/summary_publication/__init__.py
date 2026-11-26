"""Daily-summary publication use case.

Owns the atomic "persist the daily summary + finalise the attempt"
transaction that the summarizer calls once it has produced a
successful generation for a date.

See :mod:`src.orchestration.summary_publication.use_case` for the
algorithm and :mod:`src.orchestration.summary_publication.repository`
for the persistence helper.

Atomicity contract
==================

Both writes happen in the **caller's** transaction. The caller
owns the commit; a ``rollback()`` between the two writes leaves zero
rows behind.
"""

from __future__ import annotations

from src.orchestration.summary_publication.repository import DailySummaryRepository
from src.orchestration.summary_publication.use_case import (
    EMPTY_DAY_FALLBACK_TEXT,
    AttemptNotInValidStateError,
    PublishDailySummaryCommand,
    PublishDailySummaryOutcome,
    publish_daily_summary,
)

__all__ = [
    "EMPTY_DAY_FALLBACK_TEXT",
    "AttemptNotInValidStateError",
    "DailySummaryRepository",
    "PublishDailySummaryCommand",
    "PublishDailySummaryOutcome",
    "publish_daily_summary",
]
