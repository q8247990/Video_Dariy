"""Finalize policy — terminal status transitions for a TaskRun row.

``finalize_task_run`` performs the in-place write that flips a row
from RUNNING (or PENDING, in the cancelled-by-user path) to a terminal
status. It writes through
:func:`src.services.pipeline_state.apply_task_status` — i.e. NO CAS —
and is therefore restricted to callers that own a locked /
freshly-loaded ORM row (the summarizer task bodies, the
supersede sweeps, and the cancelled-by-user refresh path). The
companion helper :func:`finalize_cancelled_task_run` additionally sets
``cancel_requested=True`` so subsequent stages short-circuit on the
"user pressed stop" signal.

**Worker terminal paths of the session pipeline must not use these
helpers**: ``src.services.pipeline_state.finalize_task_run_cas`` is
the single-CAS entry (status + ``finished_at`` + ``message`` + detail
merge + audit in one gated UPDATE) so a zombie worker whose row was
terminalized by recovery can never stamp it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from src.core.pipeline_constants import TaskStatus
from src.models.task_run import TaskRun
from src.services.dispatch.dedupe import ensure_dict_detail
from src.services.pipeline_state import apply_task_status


def finalize_task_run(
    db: Session,
    task_run: TaskRun,
    status: str,
    message: str | None = None,
    detail_json: dict[str, Any] | None = None,
) -> None:
    """Flip ``task_run`` into ``status``, stamp ``finished_at``, merge details.

    The status write goes through
    :func:`src.services.pipeline_state.apply_task_status`, so the inline
    ``detail_json`` audit and the append-only ``pipeline_transition_log``
    row land in the caller's session together with the business UPDATE.

    Merges ``detail_json`` keyword into the existing
    :attr:`TaskRun.detail_json` payload; existing keys win only when
    the new value is missing (i.e. ``dict.update`` semantics).
    """
    apply_task_status(
        db,
        task_run,
        TaskStatus(status),
        reason=message or f"Finalized as {status}",
        source="finalize_task_run",
    )
    task_run.message = message
    task_run.finished_at = datetime.now(timezone.utc)
    if detail_json is not None:
        merged = ensure_dict_detail(task_run.detail_json)
        merged.update(detail_json)
        task_run.detail_json = merged


def finalize_cancelled_task_run(
    db: Session,
    task_run: TaskRun,
    message: str | None = None,
    detail_json: dict[str, Any] | None = None,
) -> None:
    """Finalize ``task_run`` as CANCELLED with the ``cancel_requested`` flag set.

    The "user pressed stop" finalizer: sets ``cancel_requested=True``
    *and* ``status=CANCELLED`` so the audit log shows both the
    request and the resulting state in a single transition.
    """
    task_run.cancel_requested = True
    finalize_task_run(
        db,
        task_run,
        TaskStatus.CANCELLED,
        message or "Task cancelled by user",
        detail_json,
    )


__all__ = [
    "finalize_cancelled_task_run",
    "finalize_task_run",
]
