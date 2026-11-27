"""Atomic, auditable state transitions for the offline video pipeline.

Every successful compare-and-set call writes **two** audit records, both
in the same transaction as the business UPDATE:

1. ``TaskRun.detail_json["transition"]`` — kept for backward compat
   with the pre-Todo-17 audit shape, so the inline
   ``detail_json`` payload a worker log always carries still has the
   ``from`` / ``to`` / ``reason`` / ``source`` fields the existing
   tests / dashboards expect.
2. ``PipelineTransitionLog`` row — the new append-only history in
   :mod:`src.models.pipeline_transition_log`. This is the durable
   audit: the row outlives the 7-day ``TaskRun`` cleanup because
   the FK is ``ON DELETE SET NULL`` rather than ``CASCADE`` or
   ``RESTRICT``.

Both writes happen in the caller's session so a single ``commit()``
persists them atomically with the CAS UPDATE itself; a lost race
(CAS matches zero rows) writes **neither**, by construction.
:func:`finalize_task_run_cas` is the terminal variant of the same
rule: one conditional UPDATE stamps ``status`` + ``finished_at`` +
``message`` (+ ``detail_json`` merge) and the audit rows only if the
UPDATE applied.

The aggregate-type ↔ status mapping is fixed:

=========================  ======================================================
Aggregate type             ``from_status`` / ``to_status``
=========================  ======================================================
``"VideoSession"``         ``SessionAnalysisStatus`` literal (open / sealed /
                           analyzing / partial / success / failed)
``"TaskRun"``              ``TaskStatus`` literal (pending / running / success /
                           skipped / failed / timeout / cancelled)
=========================  ======================================================

See :mod:`src.models.pipeline_transition_log` for the row contract.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

from sqlalchemy.orm import Session

from src.core.pipeline_constants import SessionAnalysisStatus, TaskStatus
from src.models.task_run import TaskRun
from src.models.video_session import VideoSession
from src.orchestration.transition_log import (
    AGGREGATE_TYPE_TASK_RUN,
    AGGREGATE_TYPE_VIDEO_SESSION,
)
from src.orchestration.transition_log import (
    record as record_transition_audit,
)

SessionTransition = tuple[SessionAnalysisStatus, SessionAnalysisStatus]
TaskTransition = tuple[TaskStatus, TaskStatus]

SESSION_ALLOWED_TRANSITIONS: Final[frozenset[SessionTransition]] = frozenset(
    {
        (SessionAnalysisStatus.OPEN, SessionAnalysisStatus.SEALED),
        (SessionAnalysisStatus.OPEN, SessionAnalysisStatus.FAILED),
        (SessionAnalysisStatus.SEALED, SessionAnalysisStatus.ANALYZING),
        (SessionAnalysisStatus.PARTIAL, SessionAnalysisStatus.ANALYZING),
        (SessionAnalysisStatus.ANALYZING, SessionAnalysisStatus.SEALED),
        (SessionAnalysisStatus.ANALYZING, SessionAnalysisStatus.PARTIAL),
        (SessionAnalysisStatus.ANALYZING, SessionAnalysisStatus.SUCCESS),
        (SessionAnalysisStatus.ANALYZING, SessionAnalysisStatus.FAILED),
        (SessionAnalysisStatus.PARTIAL, SessionAnalysisStatus.SEALED),
        (SessionAnalysisStatus.FAILED, SessionAnalysisStatus.SEALED),
        (SessionAnalysisStatus.SUCCESS, SessionAnalysisStatus.SEALED),
    }
)

TASK_RUN_ALLOWED_TRANSITIONS: Final[frozenset[TaskTransition]] = frozenset(
    {
        (TaskStatus.PENDING, TaskStatus.RUNNING),
        (TaskStatus.PENDING, TaskStatus.CANCELLED),
        (TaskStatus.PENDING, TaskStatus.TIMEOUT),
        (TaskStatus.RUNNING, TaskStatus.SUCCESS),
        (TaskStatus.RUNNING, TaskStatus.SKIPPED),
        (TaskStatus.RUNNING, TaskStatus.FAILED),
        (TaskStatus.RUNNING, TaskStatus.TIMEOUT),
        (TaskStatus.RUNNING, TaskStatus.CANCELLED),
    }
)


@dataclass(frozen=True, slots=True)
class PipelineTransitionConflict(Exception):
    """Raised before a transition that is not in the central state machine."""

    entity: str
    from_status: str
    to_status: str

    def __str__(self) -> str:
        return f"Illegal {self.entity} transition: {self.from_status} -> {self.to_status}"


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """Outcome of a conditional state update; ``applied=False`` means lost race."""

    applied: bool


def _record_transition(
    task_run: TaskRun,
    from_status: str,
    to_status: str,
    reason: str,
    source: str,
) -> None:
    detail = dict(task_run.detail_json) if isinstance(task_run.detail_json, dict) else {}
    detail["transition"] = {
        "from": from_status,
        "to": to_status,
        "reason": reason,
        "source": source,
    }
    task_run.detail_json = detail


def transition_session(
    db: Session,
    session_id: int,
    from_status: SessionAnalysisStatus,
    to_status: SessionAnalysisStatus,
    *,
    reason: str,
    source: str,
    task_run: TaskRun | None = None,
    force: bool = False,
) -> TransitionResult:
    """Compare-and-set a session state, the inline audit, and the append-only audit row.

    The CAS UPDATE, the ``task_run.detail_json`` embed, and the
    ``PipelineTransitionLog`` row all sit in the caller's session; a
    single ``commit()`` persists them atomically. A lost race (CAS
    matches zero rows, or the optional ``task_run.cancel_requested``
    short-circuit fires) writes **none** of the three.

    Args:
        db: Caller-owned SQLAlchemy session.
        session_id: ``video_session.id`` to transition.
        from_status: Pre-transition status.
        to_status: Post-transition status. Must be in
            :data:`SESSION_ALLOWED_TRANSITIONS` from ``from_status``,
            else :class:`PipelineTransitionConflict` raises.
        reason: Operator-facing reason (stored on both the inline
            ``detail_json`` embed and the ``pipeline_transition_log``
            row).
        source: Caller identity (function / module name). Required.
        task_run: Optional driving ``TaskRun``. When supplied, the
            inline ``detail_json`` embed is updated so the same row
            that drove the transition still carries a one-step audit;
            the append-only audit row correlates with the row via
            ``task_run_id``.
        force: When ``True`` the ``task_run.cancel_requested``
            short-circuit is bypassed. Reserved for system-initiated
            cancel transitions that need to roll the session back to
            ``SEALED`` despite the driving task run being in
            ``cancel_requested=True`` state.

    Returns:
        :class:`TransitionResult`. ``applied=True`` means the CAS
        UPDATE wrote and both audits landed in the session;
        ``applied=False`` is a lost race that wrote nothing.

    Raises:
        :class:`PipelineTransitionConflict`: when
            ``(from_status, to_status)`` is not in
            :data:`SESSION_ALLOWED_TRANSITIONS`. Checked **before**
            any database work so an illegal transition cannot leave a
            half-written audit row behind.
    """
    if (from_status, to_status) not in SESSION_ALLOWED_TRANSITIONS:
        raise PipelineTransitionConflict("VideoSession", from_status.value, to_status.value)
    if not force and task_run is not None and task_run.cancel_requested:
        return TransitionResult(applied=False)

    updated = (
        db.query(VideoSession)
        .filter(
            VideoSession.id == session_id,
            VideoSession.analysis_status == from_status,
        )
        .update({VideoSession.analysis_status: to_status}, synchronize_session=False)
    )
    if not updated:
        return TransitionResult(applied=False)
    if task_run is not None:
        _record_transition(task_run, from_status.value, to_status.value, reason, source)
    synced_session = db.get(VideoSession, session_id)
    if synced_session is not None:
        synced_session.analysis_status = to_status
    record_transition_audit(
        db,
        aggregate_type=AGGREGATE_TYPE_VIDEO_SESSION,
        aggregate_id=session_id,
        from_status=from_status.value,
        to_status=to_status.value,
        reason=reason,
        source=source,
        task_run_id=task_run.id if task_run is not None else None,
    )
    return TransitionResult(applied=True)


def apply_task_status(
    db: Session,
    task_run: TaskRun,
    to_status: TaskStatus,
    *,
    reason: str,
    source: str,
) -> None:
    """Write a TaskRun status through the central state machine.

    Use this for rows the caller already owns (the worker-bind /
    locked-row path in :mod:`src.services.dispatch.worker_bind`,
    supersede / timeout sweeps). Worker terminal paths must use
    :func:`finalize_task_run_cas` instead so the terminal write is a
    CAS against the worker's own row. It records the same inline and
    append-only audit rows as :func:`transition_task_run` but does not
    issue a CAS UPDATE, so it fits code paths holding a locked /
    freshly-loaded ORM row. An illegal transition raises
    :class:`PipelineTransitionConflict`; a same-status call is a no-op.
    """
    from_status = TaskStatus(task_run.status)
    if from_status == to_status:
        return
    if (from_status, to_status) not in TASK_RUN_ALLOWED_TRANSITIONS:
        raise PipelineTransitionConflict("TaskRun", from_status.value, to_status.value)
    task_run.status = to_status
    _record_transition(task_run, from_status.value, to_status.value, reason, source)
    record_transition_audit(
        db,
        aggregate_type=AGGREGATE_TYPE_TASK_RUN,
        aggregate_id=task_run.id,
        from_status=from_status.value,
        to_status=to_status.value,
        reason=reason,
        source=source,
        task_run_id=task_run.id,
    )


def transition_task_run(
    db: Session,
    task_run_id: int,
    from_status: TaskStatus,
    to_status: TaskStatus,
    *,
    reason: str,
    source: str,
) -> TransitionResult:
    """Compare-and-set a task status, the inline audit, and the append-only audit row.

    Mirrors :func:`transition_session` for the ``TaskRun`` aggregate.
    The single matching ``TaskRun`` row is fetched first so the
    "transition had no driving TaskRun" audit row that follows the
    CAS UPDATE carries the post-transition ``task_run_id``; the same
    row drives the inline ``detail_json`` embed.

    Args:
        db: Caller-owned SQLAlchemy session.
        task_run_id: ``task_run.id`` to transition.
        from_status: Pre-transition status.
        to_status: Post-transition status. Must be in
            :data:`TASK_RUN_ALLOWED_TRANSITIONS` from ``from_status``,
            else :class:`PipelineTransitionConflict` raises.
        reason: Operator-facing reason.
        source: Caller identity.

    Returns:
        :class:`TransitionResult`. ``applied=False`` means the row
        was missing or already in a different ``from_status`` (lost
        race / cancellation / illegal-source) and **no** audit row
        was written.

    Raises:
        :class:`PipelineTransitionConflict`: when
            ``(from_status, to_status)`` is not in
            :data:`TASK_RUN_ALLOWED_TRANSITIONS`.
    """
    if (from_status, to_status) not in TASK_RUN_ALLOWED_TRANSITIONS:
        raise PipelineTransitionConflict("TaskRun", from_status.value, to_status.value)

    task_run = db.query(TaskRun).filter(TaskRun.id == task_run_id).first()
    if task_run is None or task_run.status != from_status:
        return TransitionResult(applied=False)
    updated = (
        db.query(TaskRun)
        .filter(TaskRun.id == task_run_id, TaskRun.status == from_status)
        .update({TaskRun.status: to_status}, synchronize_session=False)
    )
    if not updated:
        return TransitionResult(applied=False)
    task_run.status = to_status
    _record_transition(task_run, from_status.value, to_status.value, reason, source)
    record_transition_audit(
        db,
        aggregate_type=AGGREGATE_TYPE_TASK_RUN,
        aggregate_id=task_run.id,
        from_status=from_status.value,
        to_status=to_status.value,
        reason=reason,
        source=source,
        task_run_id=task_run.id,
    )
    return TransitionResult(applied=True)


class _AnyLeaseOwner:
    """Sentinel type for :data:`ANY_LEASE_OWNER` (no ``lease_owner`` predicate)."""

    __slots__ = ()


#: Pass as ``finalize_task_run_cas(..., lease_owner=ANY_LEASE_OWNER)`` (the
#: default) to gate the CAS on ``status`` only — for callers that own the
#: row without a captured lease owner (e.g. the user-cancel path).
ANY_LEASE_OWNER: Final = _AnyLeaseOwner()


def finalize_task_run_cas(
    db: Session,
    task_run_id: int,
    from_status: TaskStatus,
    to_status: TaskStatus,
    *,
    reason: str,
    source: str,
    message: str | None = None,
    detail_json: dict[str, Any] | None = None,
    lease_owner: str | None | _AnyLeaseOwner = ANY_LEASE_OWNER,
    cancel_requested: bool | None = None,
) -> TransitionResult:
    """Single-CAS terminal write: status + ``finished_at`` + message (+ detail merge).

    The worker terminal path of the state machine: merges what used to
    be ``transition_task_run(...)`` + ``finalize_task_run(...)`` (two
    writes for one logical transition) into ONE conditional UPDATE
    gated on ``id AND status = from_status`` and — when a lease owner
    is supplied — ``AND lease_owner = lease_owner``. Because recovery
    always terminalizes the old row (and issues a fresh TaskRun), a
    zombie worker's CAS can never apply: ``applied=False`` writes
    **nothing** (no status, no stamps, no audit rows) and returns the
    explicit not-applied result for the caller to act on; it never
    raises for a lost race.

    ``cancel_requested`` (when not ``None``) is stamped in the **same**
    conditional UPDATE — the supersede path uses it so the running
    worker observes the cancellation flag at its next boundary without
    a second write that could split from the terminal flip.

    The illegal-transition guard still raises
    :class:`PipelineTransitionConflict` **before** any database work
    (a coding error, not a race).

    On success the in-session ORM row (if loaded) is synced to the
    post-transition values, the inline ``detail_json["transition"]``
    embed and the append-only ``PipelineTransitionLog`` row are
    written in the caller's session, and a single ``commit()`` by the
    caller persists everything atomically.
    """
    if (from_status, to_status) not in TASK_RUN_ALLOWED_TRANSITIONS:
        raise PipelineTransitionConflict("TaskRun", from_status.value, to_status.value)

    predicates = [TaskRun.id == task_run_id, TaskRun.status == from_status]
    if lease_owner is not ANY_LEASE_OWNER:
        predicates.append(TaskRun.lease_owner == lease_owner)

    task_run = db.query(TaskRun).filter(TaskRun.id == task_run_id).first()
    if task_run is None or task_run.status != from_status:
        return TransitionResult(applied=False)
    if lease_owner is not ANY_LEASE_OWNER and task_run.lease_owner != lease_owner:
        return TransitionResult(applied=False)

    now = datetime.now(timezone.utc)
    # Optional terminal stamps ride the SAME conditional UPDATE (and the
    # same in-memory sync, below) as status + finished_at: no second write
    # may split a terminal flip from its message / cancel_requested flag.
    optional_stamps: tuple[tuple[Any, Any], ...] = (
        (TaskRun.message, message),
        (TaskRun.cancel_requested, cancel_requested),
    )
    values: dict[Any, Any] = {TaskRun.status: to_status, TaskRun.finished_at: now}
    values.update({column: value for column, value in optional_stamps if value is not None})
    updated = db.query(TaskRun).filter(*predicates).update(values, synchronize_session=False)
    if not updated:
        return TransitionResult(applied=False)

    task_run.status = to_status
    task_run.finished_at = now
    for column, value in optional_stamps:
        if value is not None:
            setattr(task_run, column.key, value)
    if detail_json:
        merged = dict(task_run.detail_json) if isinstance(task_run.detail_json, dict) else {}
        merged.update(detail_json)
        task_run.detail_json = merged
    _record_transition(task_run, from_status.value, to_status.value, reason, source)
    record_transition_audit(
        db,
        aggregate_type=AGGREGATE_TYPE_TASK_RUN,
        aggregate_id=task_run.id,
        from_status=from_status.value,
        to_status=to_status.value,
        reason=reason,
        source=source,
        task_run_id=task_run.id,
    )
    return TransitionResult(applied=True)
