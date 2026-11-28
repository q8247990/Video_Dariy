"""Full session-build trigger use case for ``POST /tasks/{id}/build/full``.

Guards (source exists, source enabled, no FULL build already active), the
``SessionBuildCommand`` construction and the commit + delivery flush all
belong to orchestration; the endpoint is pure transport.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from src.contracts.commands import SessionBuildCommand
from src.core.i18n import t
from src.domain.enums import ScanMode, TaskType
from src.models.video_source import VideoSource
from src.orchestration.tasks.use_case_dispatch import (
    TaskDispatchResult,
    run_dispatch_with_delivery,
)
from src.ports.task_dispatcher import TaskDispatcherPort
from src.services.dispatch import is_singleton_task_running


def trigger_full_build_use_case(
    db: Session,
    *,
    source_id: int,
    locale: str,
    orchestrator: TaskDispatcherPort,
) -> TaskDispatchResult:
    """Dispatch a FULL scan session build for ``source_id``.

    Legacy behaviour preserved verbatim:

    * unknown source → ``4002`` (``source.not_found``);
    * disabled source → ``4004`` (``task.source_disabled``);
    * a PENDING/RUNNING FULL build for the same source → ``4004``
      (``task.full_build_running``);
    * broker unavailable → ``5001`` (``task.queue_unavailable``), business
      write rolled back by the delivery flow.
    """

    source = db.query(VideoSource).filter(VideoSource.id == source_id).first()
    if source is None:
        return TaskDispatchResult(error_code=4002, error_message=t("source.not_found", locale))
    if not source.enabled:
        return TaskDispatchResult(error_code=4004, error_message=t("task.source_disabled", locale))

    if is_singleton_task_running(db, TaskType.SESSION_BUILD, source_id, scan_mode=ScanMode.FULL):
        return TaskDispatchResult(
            error_code=4004, error_message=t("task.full_build_running", locale)
        )

    def _dispatch() -> str | None:
        return orchestrator.dispatch_session_build(
            db,
            SessionBuildCommand(source_id=source_id, scan_mode=ScanMode.FULL),
        )

    return run_dispatch_with_delivery(
        db,
        locale=locale,
        task_type=TaskType.SESSION_BUILD,
        target=source_id,
        dispatch=_dispatch,
    )


__all__ = ["trigger_full_build_use_case"]
