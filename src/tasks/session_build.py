"""Session build Celery tasks: ``hot_build_task`` and ``full_build_task``.

Two thin Celery tasks sharing the same orchestrator in
:mod:`src.orchestration.pipeline.session_build`. The slim tasks
open the ``task_db_session`` and delegate the whole pipeline
(TaskRun binding, scan-window policy, the five stages, TaskRun
finalize, analyzer dispatch) to the orchestration module; the
stages (discovery / dedupe / reducer / seal policy) all live in
:mod:`src.services.session_build` so they can be unit-tested
without a Celery broker.
"""

from __future__ import annotations

from typing import Any

from src.core.celery_app import celery_app
from src.db.session import task_db_session
from src.orchestration.pipeline.session_build import run_full_build, run_hot_build
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries


@celery_app.task(bind=True, time_limit=3600)  # type: ignore[untyped-decorator]
def hot_build_task(self: Any, source_id: int) -> dict[str, Any]:
    """HOT-mode task: heartbeat-driven scan of recent files."""
    queue_task_id = str(getattr(getattr(self, "request", None), "id", "") or "")
    with pending_deliveries() as deliveries:
        with task_db_session() as db:
            result = run_hot_build(db, source_id=source_id, queue_task_id=queue_task_id)
    # The build commits the sealed-session analysis intents; publish them
    # immediately instead of waiting for the next heartbeat sweep.
    with task_db_session() as db:
        flush_task_deliveries(db, deliveries)
    return result


@celery_app.task(bind=True, soft_time_limit=258000, time_limit=259200)  # type: ignore[untyped-decorator]  # soft/hard: 3d - ~20min/1min
def full_build_task(self: Any, source_id: int) -> dict[str, Any]:
    """FULL-mode task: user-driven scan of the entire history up to the hot boundary.

    Carries its own ``soft_time_limit``: without it the global
    ``task_soft_time_limit`` (3300s) would raise ``SoftTimeLimitExceeded``
    on a legitimate multi-day FULL around the 55-minute mark. The soft
    limit fires first so the orchestration's ``except Exception`` path
    finalizes the TaskRun as FAILED before the hard kill.
    """
    queue_task_id = str(getattr(getattr(self, "request", None), "id", "") or "")
    with pending_deliveries() as deliveries:
        with task_db_session() as db:
            result = run_full_build(db, source_id=source_id, queue_task_id=queue_task_id)
    # The build commits the sealed-session analysis intents; publish them
    # immediately instead of waiting for the next heartbeat sweep.
    with task_db_session() as db:
        flush_task_deliveries(db, deliveries)
    return result


__all__ = ["full_build_task", "hot_build_task"]
