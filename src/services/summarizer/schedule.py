"""Scheduling helpers: home timezone and the daily dispatch trigger."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from src.models.daily_summary import DailySummary
from src.models.daily_summary_attempt import DailySummaryGenerationAttempt
from src.services.home_timezone import get_home_timezone
from src.services.onboarding import DEFAULT_DAILY_SUMMARY_SCHEDULE
from src.services.system_config_registry import (
    DAILY_SUMMARY_SCHEDULE,
    get_config,
)


# --- schedule.py ---
def get_daily_schedule(db: Session) -> str:
    """Read the configured ``daily_summary_schedule`` or the default."""
    value = get_config(db, DAILY_SUMMARY_SCHEDULE)
    return str(value) if value else DEFAULT_DAILY_SUMMARY_SCHEDULE


# --- schedule.py ---
def parse_schedule_time(value: str) -> tuple[int, int]:
    """Parse ``HH:MM`` into ``(hour, minute)``.

    Raises:
        ValueError: when the input is not a valid ``HH:MM`` value.
    """
    text = value.strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError("schedule format must be HH:MM")

    hour = int(parts[0])
    minute = int(parts[1])
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError("schedule value out of range")
    return hour, minute


# --- schedule.py ---
def resolve_target_date(now: datetime) -> date:
    """Return the summary target date: yesterday in the supplied ``now``."""
    return (now - timedelta(days=1)).date()


# --- schedule.py ---
def has_generation_attempt_or_summary(db: Session, target_date: date) -> bool:
    """Return ``True`` when this date was already dispatched or published.

    Read-only one-shot gate backed purely by EXISTING facts: a
    published ``daily_summary`` row, or ANY
    ``daily_summary_generation_attempt`` row for the date. The attempt
    table is append-only and its status CHECK constrains every row to
    the eight legal states, which partition exactly into the active set
    (``claimed`` / ``queued`` / ``running`` —
    :func:`~src.orchestration.daily_summary.attempt_repository.DailySummaryAttemptRepository.find_active_for_date`)
    and the terminal set
    (:func:`~src.orchestration.daily_summary.attempt_repository.DailySummaryAttemptRepository.find_terminal_for_date`),
    so "any attempt row" is equivalent to "active OR terminal attempt"
    without enumerating statuses here.

    Counting TERMINAL attempts preserves the historical
    "at most one scheduled generation per date" semantics: a failed /
    timed-out attempt never re-enters the 60-second auto-retry loop.
    Recovery from a crashed generation is the operator's manual
    ``POST /api/v1/tasks/summarize`` (a terminal attempt frees the
    partial unique index, so the manual claim succeeds).

    ``task_run`` rows are deliberately NOT consulted: the partial
    unique index on the active ``dedupe_key`` already serializes
    concurrent dispatches at INSERT time
    (:func:`src.services.dispatch.claim.create_pending_task_run`).
    """
    exists_summary = (
        db.query(DailySummary.id).filter(DailySummary.summary_date == target_date).first()
        is not None
    )
    if exists_summary:
        return True

    exists_attempt = (
        db.query(DailySummaryGenerationAttempt.id)
        .filter(DailySummaryGenerationAttempt.summary_date == target_date)
        .first()
        is not None
    )
    return exists_attempt


# --- schedule.py ---
def scheduled_local_datetime(now: datetime, schedule_text: str, zone: ZoneInfo) -> datetime:
    """Return the local ``(today, HH:MM)`` datetime for ``schedule_text``."""
    hour, minute = parse_schedule_time(schedule_text)
    return datetime.combine(now.date(), time(hour, minute), tzinfo=zone)


__all__ = [
    "get_daily_schedule",
    "get_home_timezone",
    "has_generation_attempt_or_summary",
    "parse_schedule_time",
    "resolve_target_date",
    "scheduled_local_datetime",
]
