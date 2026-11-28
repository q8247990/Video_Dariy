"""TaskRun read use case for ``GET /tasks/runs``.

The transport layer owns pagination *presentation* (page bounds validated by
FastAPI ``Query``, and the ``PaginatedResponse`` envelope); this use case owns
the query semantics: which columns are filterable, and the newest-first
ordering the UI depends on.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from src.models.task_run import TaskRun


def list_task_runs(
    db: Session,
    *,
    page: int,
    page_size: int,
    task_type: str | None = None,
    status: str | None = None,
) -> tuple[list[TaskRun], int]:
    """Return the ``(page rows, total)`` pair for the task-run list view."""

    query = db.query(TaskRun)
    if task_type:
        query = query.filter(TaskRun.task_type == task_type)
    if status:
        query = query.filter(TaskRun.status == status)

    query = query.order_by(TaskRun.created_at.desc())
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return list(rows), int(total)


__all__ = ["list_task_runs"]
