"""Protocol for the daily-summary attempt repository.

The summarizer stages need the attempt repository's transitions but must
not import the application implementation. This Protocol is the shared
type seam; the concrete repository in
:mod:`src.orchestration.daily_summary.attempt_repository` satisfies it
structurally.

The row shape is expressed through the domain-level
:class:`~src.domain.attempt.AttemptRecord` Protocol so this port never
imports ``src.models`` (ports may depend only on ports, contracts and
domain per ADR 0018).
"""

from __future__ import annotations

from datetime import date
from typing import Protocol

from src.domain.attempt import AttemptRecord, ClaimedAttempt


class AttemptRepositoryPort(Protocol):
    def next_attempt_no(self, summary_date: date) -> int: ...

    def claim(
        self,
        *,
        summary_date: date,
        attempt_no: int,
        triggered_by: str | None,
        task_run_id: int | None,
    ) -> ClaimedAttempt: ...

    def find_active_for_date(self, summary_date: date) -> AttemptRecord | None: ...

    def mark_running(
        self,
        attempt_id: int,
        *,
        events_count: int | None = None,
        input_token_estimate: int | None = None,
    ) -> AttemptRecord | None: ...

    def mark_failed(
        self,
        attempt_id: int,
        *,
        error_type: str,
        last_error: str,
        failure_reason: str,
    ) -> AttemptRecord | None: ...

    def mark_cancelled(
        self,
        attempt_id: int,
        *,
        last_error: str,
    ) -> AttemptRecord | None: ...


__all__ = ["AttemptRepositoryPort", "ClaimedAttempt"]
