"""Session analysis Celery task: thin wrapper over the orchestration module.

The pipeline stages live in :mod:`src.services.analysis`, and the
pipeline body (claim + plan + sub-chunk loop + finalize + failure
handling) lives in :mod:`src.orchestration.pipeline.analyzer`. This task
entry only:

* builds the ``queue_task_id`` from the Celery request;
* delegates to :func:`run_session_analysis` in the orchestration
  module, which owns the whole pipeline (including its DB session).

This module deliberately exposes **only** ``analyze_session_task``:
the Celery registry name (``src.tasks.analyzer.analyze_session_task``)
is the stable dispatch contract referenced by the outbox registry and
the celery dispatcher. Pipeline helpers live in
:mod:`src.orchestration.pipeline.analyzer` and are called directly from
there — tests inject an :class:`~src.services.analysis.contracts.AnalysisPorts`
bundle via the application-layer holder
(:func:`src.orchestration.container_holder.set_analysis_ports_for_tests`)
instead of monkey-patching internal helper symbols.
"""

from __future__ import annotations

from typing import Any

from src.core.celery_app import celery_app
from src.db.session import task_db_session
from src.orchestration.container_holder import get_analysis_ports
from src.orchestration.pipeline.analyzer import run_session_analysis
from src.services.analysis.contracts import DEADLOCK_MAX_RETRIES
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries


@celery_app.task(bind=True, max_retries=DEADLOCK_MAX_RETRIES)  # type: ignore[untyped-decorator]
def analyze_session_task(self: Any, session_id: int, priority: str = "hot") -> dict[str, Any]:
    """Analyze a sealed session using LLM vision.

    Dispatched to ``analysis_hot`` or ``analysis_full`` and consumed
    by the dedicated ``vision-worker`` Celery process
    (``-Q analysis_hot,analysis_full --concurrency=1``, supervised
    inside the backend container); the worker process runs at most
    one session analysis task at a time. The fencing guards in the
    analysis stages are the new defence against two workers
    overlapping on the same ``(session, queue_task_id)``.
    """
    queue_task_id = str(getattr(getattr(self, "request", None), "id", "") or "")
    with pending_deliveries() as deliveries:
        result = run_session_analysis(
            self=self,
            session_id=session_id,
            priority=priority,
            queue_task_id=queue_task_id,
            ports=get_analysis_ports(),
        )
        with task_db_session() as db:
            flush_task_deliveries(db, deliveries)
    return result


__all__ = ["analyze_session_task"]
