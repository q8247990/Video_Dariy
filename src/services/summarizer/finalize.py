"""Attempt lifecycle and the terminal publication step."""

from __future__ import annotations

from datetime import date

from src.models.daily_summary_attempt import DailySummaryGenerationAttempt
from src.orchestration.ports.attempt_repository import AttemptRepositoryPort, ClaimedAttempt


# --- lifecycle.py ---
def claim_attempt(
    repo: AttemptRepositoryPort,
    *,
    summary_date: date,
    triggered_by: str | None,
    task_log_id: int | None,
) -> ClaimedAttempt:
    """Claim the per-date active slot via the supplied repository."""
    attempt_no = repo.next_attempt_no(summary_date)
    return repo.claim(
        summary_date=summary_date,
        attempt_no=attempt_no,
        triggered_by=triggered_by,
        task_log_id=task_log_id,
    )


# --- lifecycle.py ---
def mark_running(
    repo: AttemptRepositoryPort,
    *,
    attempt_id: int,
    events_count: int | None = None,
    input_token_estimate: int | None = None,
) -> DailySummaryGenerationAttempt | None:
    """Flip ``claimed`` / ``queued`` → ``running`` on the attempt row."""
    return repo.mark_running(
        attempt_id,
        events_count=events_count,
        input_token_estimate=input_token_estimate,
    )


# --- lifecycle.py ---
def attempt_already_running(
    repo: AttemptRepositoryPort, summary_date: date
) -> DailySummaryGenerationAttempt | None:
    """Return the active attempt row if one already holds the date slot."""
    return repo.find_active_for_date(summary_date)


# --- lifecycle.py ---
def mark_failed(
    repo: AttemptRepositoryPort,
    *,
    attempt_id: int,
    error_type: str,
    last_error: str,
    failure_reason: str,
) -> DailySummaryGenerationAttempt | None:
    """Move ``running`` → ``failed`` with operator-facing diagnostics."""
    return repo.mark_failed(
        attempt_id,
        error_type=error_type,
        last_error=last_error,
        failure_reason=failure_reason,
    )


# --- lifecycle.py ---
def mark_cancelled(
    repo: AttemptRepositoryPort,
    *,
    attempt_id: int,
    last_error: str,
) -> DailySummaryGenerationAttempt | None:
    """Move ``claimed`` / ``queued`` / ``running`` → ``cancelled``."""
    return repo.mark_cancelled(attempt_id, last_error=last_error)


__all__ = [
    "attempt_already_running",
    "claim_attempt",
    "mark_cancelled",
    "mark_failed",
    "mark_running",
]
