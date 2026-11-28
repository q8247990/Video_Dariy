"""``POST /daily-summaries/generate-all`` orchestration.

Owns the whole write flow the endpoint used to hand-roll:

* derive the target dates from successful sessions (one per calendar day
  the sessions span);
* skip dates that already have an active generation task (dedupe against
  the PENDING / RUNNING ``TaskRun`` rows, same lookup the dispatcher
  gate uses);
* dispatch one ``GenerateDailySummaryCommand`` per remaining date inside
  the commit-then-publish flow (ADR 0013: the ``TaskDelivery`` intents
  stage in the same transaction as the business writes, the transaction
  commits, only then are the intents flushed to the broker).

The endpoint only maps the result onto the ``BaseResponse`` envelope.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from src.contracts.commands import GenerateDailySummaryCommand
from src.core.i18n import t
from src.domain.enums import SessionAnalysisStatus, TaskType
from src.models.video_session import VideoSession
from src.ports.task_dispatcher import TaskDispatcherPort
from src.services.dispatch import build_dedupe_key, find_duplicate_active_task
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries

logger = logging.getLogger(__name__)

# Business codes mirrored from src.api.error_status.BusinessCode (orchestration
# must not import the transport layer): 4004 UNPROCESSABLE_ENTITY,
# 5001 UPSTREAM_ERROR.
_CODE_UNPROCESSABLE = 4004
_CODE_UPSTREAM_ERROR = 5001


@dataclass(frozen=True)
class GenerateAllDailySummariesResult:
    """Outcome of the batch dispatch.

    ``error_code`` follows the project's business code convention (``0`` on
    success; ``4004`` when no successful session yields a date; ``5001`` when
    the queue / database transaction failed and has been rolled back). Date
    fields are pre-stringified so the transport envelope stays a pure mapping.
    """

    error_code: int
    error_message: str = ""
    earliest_date: str | None = None
    latest_date: str | None = None
    target_dates: list[str] = field(default_factory=list)
    queued_count: int = 0
    skipped_count: int = 0
    task_ids: list[str] = field(default_factory=list)
    skipped_dates: list[str] = field(default_factory=list)


def _has_active_daily_summary_task(db: Session, target_date: date) -> bool:
    dedupe_key = build_dedupe_key(
        TaskType.DAILY_SUMMARY_GENERATION,
        None,
        {"target_date": str(target_date)},
    )
    return (
        find_duplicate_active_task(db, TaskType.DAILY_SUMMARY_GENERATION, None, dedupe_key)
        is not None
    )


def generate_all_daily_summaries_use_case(
    db: Session,
    *,
    locale: str,
    orchestrator: TaskDispatcherPort,
) -> GenerateAllDailySummariesResult:
    """Queue one daily-summary generation task per date with successful sessions."""
    session_end_times = (
        db.query(VideoSession.session_end_time)
        .filter(VideoSession.analysis_status == SessionAnalysisStatus.SUCCESS)
        .order_by(VideoSession.session_end_time.asc())
        .all()
    )
    if not session_end_times:
        return GenerateAllDailySummariesResult(
            error_code=_CODE_UNPROCESSABLE, error_message=t("summary.no_sessions", locale)
        )

    target_dates = sorted({item[0].date() for item in session_end_times if item[0] is not None})
    if not target_dates:
        return GenerateAllDailySummariesResult(
            error_code=_CODE_UNPROCESSABLE, error_message=t("summary.no_sessions", locale)
        )

    earliest_date = target_dates[0]
    latest_date = target_dates[-1]
    queued_task_ids: list[str] = []
    skipped_dates: list[str] = []

    with pending_deliveries() as deliveries:
        try:
            for current_date in target_dates:
                if _has_active_daily_summary_task(db, current_date):
                    skipped_dates.append(str(current_date))
                else:
                    task_id = orchestrator.dispatch_generate_daily_summary(
                        db,
                        GenerateDailySummaryCommand(target_date_str=str(current_date)),
                    )
                    queued_task_ids.append(str(task_id))
            db.commit()
            flush_task_deliveries(db, deliveries)
        except OperationalError as exc:
            db.rollback()
            logger.exception("Failed to queue daily summary generation batch")
            return GenerateAllDailySummariesResult(
                error_code=_CODE_UPSTREAM_ERROR,
                error_message=t("task.queue_unavailable", locale, error=exc),
            )

    return GenerateAllDailySummariesResult(
        error_code=0,
        earliest_date=str(earliest_date),
        latest_date=str(latest_date),
        target_dates=[str(item) for item in target_dates],
        queued_count=len(queued_task_ids),
        skipped_count=len(skipped_dates),
        task_ids=queued_task_ids,
        skipped_dates=skipped_dates,
    )


__all__ = ["GenerateAllDailySummariesResult", "generate_all_daily_summaries_use_case"]
