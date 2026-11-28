"""TaskRun delete use case for ``DELETE /tasks/runs/{id}``.

Deleting an *active* run would strand the worker that owns it, so the
``PENDING`` / ``RUNNING`` guard is a business rule and lives here together
with the row lookup and the commit — the endpoint only maps the outcome onto
``BaseResponse``.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from src.core.i18n import t
from src.domain.enums import TaskStatus
from src.models.task_run import TaskRun


@dataclass(frozen=True)
class DeleteTaskRunResult:
    """Outcome of :func:`delete_task_run_use_case` (``error_code`` ``0`` on success)."""

    error_code: int
    error_message: str = ""


def delete_task_run_use_case(
    db: Session,
    *,
    task_run_id: int,
    locale: str,
) -> DeleteTaskRunResult:
    """Delete a finished task run, committing when (and only when) it is deletable.

    Mirrors the legacy endpoint exactly:

    * missing row → ``4002`` (``task.run_not_found``);
    * ``PENDING`` / ``RUNNING`` row → ``4004`` (``task.cannot_delete_active``),
      nothing is written;
    * anything else → the row is deleted and the transaction committed.
    """

    row = db.query(TaskRun).filter(TaskRun.id == task_run_id).first()
    if row is None:
        return DeleteTaskRunResult(error_code=4002, error_message=t("task.run_not_found", locale))

    if row.status in {TaskStatus.PENDING, TaskStatus.RUNNING}:
        return DeleteTaskRunResult(
            error_code=4004,
            error_message=t("task.cannot_delete_active", locale),
        )

    db.delete(row)
    db.commit()
    return DeleteTaskRunResult(error_code=0)


__all__ = ["DeleteTaskRunResult", "delete_task_run_use_case"]
