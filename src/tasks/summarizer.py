"""Daily-summary Celery tasks - thin wrappers over the orchestration module.

Owns the two Celery task decorators; the dispatch guard / claim +
evidence / LLM phase / publish + finalize logic lives in
:mod:`src.tasks._summarizer_orchestration`. ``generate_daily_summary_task``
binds the ``TaskLog`` and handles the top-level commit and
``TaskCancellationRequested`` envelope.

This module deliberately exposes **only** the two tasks: the Celery
registry names (``src.tasks.summarizer.dispatch_scheduled_daily_summary_task``
/ ``src.tasks.summarizer.generate_daily_summary_task``) are the stable
dispatch contracts referenced by the outbox registry and the celery
dispatcher. Pipeline helpers live in
:mod:`src.tasks._summarizer_orchestration` and are called directly
from there.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from src.core.celery_app import celery_app
from src.core.pipeline_constants import TaskType
from src.db.session import task_db_session
from src.orchestration.container_holder import get_container
from src.orchestration.summary_attempt.repository import DailySummaryAttemptRepository
from src.services.dispatch import (
    TaskCancellationRequested,
    bind_or_create_running_task_log,
    finalize_cancelled_task_log,
    get_task_log_for_update,
)
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries
from src.services.home_timezone import home_now
from src.services.summarizer import get_home_timezone
from src.tasks._summarizer_orchestration import run_daily_summary_generation, run_dispatch_scheduled

logger = logging.getLogger(__name__)


@celery_app.task(bind=True)  # type: ignore[untyped-decorator]
def dispatch_scheduled_daily_summary_task(self: Any) -> dict[str, Any]:
    """Celery-beat entry point: dispatch today's daily-summary task if due."""
    with pending_deliveries() as deliveries:
        with task_db_session() as db:
            now = home_now(get_home_timezone(db))
            result = run_dispatch_scheduled(db, container=get_container(), now=now)
    with task_db_session() as db:
        flush_task_deliveries(db, deliveries)
    return result


@celery_app.task(bind=True)  # type: ignore[untyped-decorator]
def generate_daily_summary_task(self: Any, target_date_str: str | None = None) -> dict[str, Any]:
    """Celery-worker entry point: generate one day's daily summary.

    Args:
        target_date_str: ISO ``YYYY-MM-DD`` date. ``None`` defaults to
            "yesterday" in the configured home timezone.

    Returns:
        ``{"summary_date": ..., "event_count": ...}`` on success;
        ``{"skipped": True, "reason": ...}`` /
        ``{"cancelled": True, ...}`` on the non-success paths.
    """
    queue_task_id = str(getattr(getattr(self, "request", None), "id", "") or "")
    container = get_container()

    with task_db_session() as db:
        if target_date_str:
            target_date = datetime.strptime(target_date_str, "%Y-%m-%d").date()
        else:
            zone = get_home_timezone(db)
            target_date = home_now(zone).date() - timedelta(days=1)

        task_log = bind_or_create_running_task_log(
            db,
            queue_task_id=queue_task_id or None,
            task_type=TaskType.DAILY_SUMMARY_GENERATION,
            task_target_id=None,
            detail_json={"target_date": str(target_date)},
        )
        if task_log is None:
            logger.warning(
                "Stale daily summary message %s for %s; task log already finalized, skipping",
                queue_task_id,
                target_date,
            )
            return {"skipped": True, "reason": "stale_message"}
        db.commit()

        with pending_deliveries() as deliveries:
            try:
                response = run_daily_summary_generation(
                    db=db,
                    target_date=target_date,
                    queue_task_id=queue_task_id,
                    container=container,
                    task_log=task_log,
                )
            except TaskCancellationRequested as exc:
                logger.info("Daily summary task cancelled for %s", target_date)
                db.rollback()
                # Cancellation only terminates this attempt. A previously published
                # summary for the same date must survive so a user can cancel a
                # retry without losing already-visible content.
                refreshed = get_task_log_for_update(db, task_log.id)
                if refreshed is not None:
                    finalize_cancelled_task_log(
                        db,
                        refreshed,
                        str(exc),
                        {"target_date": str(target_date), "cancelled": True},
                    )
                # A committed active attempt correlated to this TaskLog
                # (claim already flushed + committed by an earlier stage)
                # must reach a terminal status in the SAME transaction:
                # otherwise the date slot stays reserved and the
                # watchdog sweep is the only recovery.
                attempt_repo = DailySummaryAttemptRepository(db)
                active_attempt = attempt_repo.find_active_for_task_log(int(task_log.id))
                if active_attempt is not None:
                    attempt_repo.mark_cancelled(
                        int(active_attempt.id),
                        last_error=str(exc)[:1024],
                    )
                db.commit()
                return {"cancelled": True, "summary_date": str(target_date)}

            db.commit()
            flush_task_deliveries(db, deliveries)
        return response


__all__ = [
    "dispatch_scheduled_daily_summary_task",
    "generate_daily_summary_task",
]
