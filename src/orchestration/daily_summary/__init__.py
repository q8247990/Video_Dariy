"""Daily-summary orchestration package.

One attempt to generate the daily summary for one date moves through the
state machine in :mod:`~src.orchestration.daily_summary.attempt`
(``claimed → queued → running → succeeded``, plus the terminal failure
paths), persisted through :mod:`~src.orchestration.daily_summary.attempt_repository`
— the *only* writer of the ``status`` column, built on the per-date
partial unique index ``(summary_date) WHERE status IN
('claimed','queued','running')`` defined in
:mod:`src.models.daily_summary_attempt`.

A successful generation is published by
:mod:`~src.orchestration.daily_summary.publication`: the ``daily_summary``
upsert and the attempt ``→ succeeded`` transition share the **caller's**
single transaction (a ``rollback()`` between the two writes leaves zero
rows behind). Failure / cancellation paths terminalize the attempt
without touching ``daily_summary``, so an already-published summary is
never destroyed by a later failed attempt.

``use_case_generate_all`` owns the batch dispatch behind
``POST /daily-summaries/generate-all``.

Response shaping lives in ``src.api.presenters.daily_summary`` (transport concern).
"""

from __future__ import annotations

from src.orchestration.daily_summary.attempt import (
    ACTIVE_STATUSES,
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    DailySummaryAttemptError,
    DailySummaryAttemptStateError,
    DailySummaryAttemptStatus,
    allowed_sources_for,
    can_transition,
    is_terminal,
    transition,
)
from src.orchestration.daily_summary.attempt_repository import (
    FAILURE_REASON_CANCELLED,
    FAILURE_REASON_TIMEOUT,
    DailySummaryAttemptOutcome,
    DailySummaryAttemptRepository,
)
from src.orchestration.daily_summary.publication import (
    EMPTY_DAY_FALLBACK_TEXT,
    AttemptNotInValidStateError,
    DailySummaryRepository,
    PublishDailySummaryCommand,
    PublishDailySummaryOutcome,
    publish_daily_summary,
)
from src.orchestration.daily_summary.use_case_generate_all import (
    GenerateAllDailySummariesResult,
    generate_all_daily_summaries_use_case,
)

__all__ = [
    "ACTIVE_STATUSES",
    "ALLOWED_TRANSITIONS",
    "EMPTY_DAY_FALLBACK_TEXT",
    "FAILURE_REASON_CANCELLED",
    "FAILURE_REASON_TIMEOUT",
    "TERMINAL_STATUSES",
    "AttemptNotInValidStateError",
    "DailySummaryAttemptError",
    "DailySummaryAttemptOutcome",
    "DailySummaryAttemptRepository",
    "DailySummaryAttemptStateError",
    "DailySummaryAttemptStatus",
    "DailySummaryRepository",
    "GenerateAllDailySummariesResult",
    "PublishDailySummaryCommand",
    "PublishDailySummaryOutcome",
    "allowed_sources_for",
    "can_transition",
    "generate_all_daily_summaries_use_case",
    "is_terminal",
    "publish_daily_summary",
    "transition",
]
