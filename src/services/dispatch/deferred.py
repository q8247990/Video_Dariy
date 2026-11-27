"""Deferred / superseded scan policy — HOT ↔ FULL precedence.

The HOT/FULL precedence rule is the only consumer of the two
counters in this module:

* HOT over an active FULL → record a deferred (skipped) TaskRun.
  The active FULL already owns the publish intent, so no second
  outbox row is created.
* FULL over an active HOT → supersede the HOT with ONE
  ``finalize_task_run_cas`` conditional UPDATE (status → CANCELLED +
  ``cancel_requested=True`` + stamps + the ``superseded=True`` audit
  flags), then dispatch the FULL via the caller's normal claim path.
  The flag lets the in-flight worker observe the cancellation at its
  next boundary; the cancellation / recovery paths own the broker
  revoke, so this policy never issues one.

The functions are intentionally small — they only mutate the
``TaskRun`` state — and rely on the caller (``CeleryTaskDispatcher``)
to issue the matching outbox event for the FULL case.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from src.core.pipeline_constants import TaskStatus, TaskType
from src.models.task_run import TaskRun
from src.services.dispatch.dedupe import build_dedupe_key, ensure_dict_detail
from src.services.pipeline_state import finalize_task_run_cas


def record_deferred_hot_scan(
    db: Session,
    source_id: int,
    active_task_run: TaskRun,
) -> TaskRun:
    """Insert a SKIPPED TaskRun row for the deferred HOT scan.

    Carries the reason (``full_scan_in_progress``) and the active
    FULL's ``task_run_id`` in ``detail_json`` so operators can trace
    the precedence decision back to its driver.
    """
    detail = ensure_dict_detail(active_task_run.detail_json)
    deferred_log = TaskRun(
        task_type=TaskType.SESSION_BUILD,
        task_target_id=source_id,
        dedupe_key=build_dedupe_key(TaskType.SESSION_BUILD, source_id, detail),
        status=TaskStatus.SKIPPED,
        message=f"Deferred hot scan: full scan in progress for source {source_id}",
        detail_json={
            "scan_mode": "hot",
            "source_id": source_id,
            "deferred": True,
            "reason": "full_scan_in_progress",
            "active_task_run_id": active_task_run.id,
        },
    )
    db.add(deferred_log)
    db.flush()
    return deferred_log


def supersede_active_hot_scan(
    db: Session,
    source_id: int,
    active_task_run: TaskRun,
) -> None:
    """Cancel ``active_task_run`` (the in-flight HOT) so the FULL can claim the source.

    One ``finalize_task_run_cas`` conditional UPDATE, gated on the
    row's CURRENT status (PENDING or RUNNING) with **no** lease-owner
    predicate, flips it to ``CANCELLED`` together with
    ``cancel_requested=True``, ``finished_at``, the message and the
    ``superseded=True`` / ``superseded_by=full_scan_request`` audit
    flags. A lost race (the row already terminalized) applies nothing.
    The ``cancel_requested`` stamp is what the worker's next
    cancellation boundary observes; the revoke side stays with the
    cancellation / recovery paths. The FULL dispatcher then issues a
    fresh ``create_pending_task_run`` / ``enqueue_command`` pair
    against the same source — the CAS releases the ``source_scan``
    dedupe slot in the same transaction.

    Kept as a dedicated policy (rather than a flag on
    :func:`src.services.dispatch.finalize.finalize_task_run`) because
    the precedence rule is product-level: a HOT-vs-FULL collision
    is its own decision tree, not a generic "cancel a task" path.
    """
    current_status = TaskStatus(active_task_run.status)
    if current_status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
        return
    finalize_task_run_cas(
        db,
        active_task_run.id,
        current_status,
        TaskStatus.CANCELLED,
        reason="superseded_by_full_scan",
        source="supersede_active_hot_scan",
        message=f"Superseded by full scan request for source {source_id}",
        detail_json={"superseded": True, "superseded_by": "full_scan_request"},
        cancel_requested=True,
    )


__all__ = [
    "record_deferred_hot_scan",
    "supersede_active_hot_scan",
]
