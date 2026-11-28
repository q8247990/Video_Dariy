"""Daily-summary Celery tasks - thin transport wrappers.

Owns the two Celery task decorators only; the dispatch guard /
TaskRun binding / claim + evidence / LLM phase / publish + finalize
logic lives in :mod:`src.orchestration.pipeline.summarizer`.

This module deliberately exposes **only** the two tasks: the Celery
registry names (``src.tasks.summarizer.dispatch_scheduled_daily_summary_task``
/ ``src.tasks.summarizer.generate_daily_summary_task``) are the stable
dispatch contracts referenced by the outbox registry and the celery
dispatcher. Pipeline helpers live in
:mod:`src.orchestration.pipeline.summarizer` and are called directly
from there.
"""

from __future__ import annotations

from typing import Any

from src.core.celery_app import celery_app
from src.db.session import task_db_session
from src.orchestration.container_holder import get_container
from src.orchestration.pipeline.summarizer import (
    execute_generate_daily_summary,
    run_dispatch_scheduled,
)
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries
from src.services.home_timezone import home_now
from src.services.summarizer import get_home_timezone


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
    return execute_generate_daily_summary(
        target_date_str=target_date_str,
        queue_task_id=queue_task_id,
        container=get_container(),
    )


__all__ = [
    "dispatch_scheduled_daily_summary_task",
    "generate_daily_summary_task",
]
