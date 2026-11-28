"""Atomic publish use case for daily summaries.

This module is the seam that turns a *successful*
``daily_summary_generation_attempt`` into two durable, atomic writes:

1. ``daily_summary`` is upserted with the LLM-produced content for the
   date.
2. The attempt is flipped ``→ succeeded`` via
   :class:`DailySummaryAttemptRepository`. The state-machine
   guard is enforced — a final attempt that has already reached a
   terminal state is rejected with
   :class:`AttemptNotInValidStateError` and the business write is
   rolled back.

Both writes happen in the **caller's** transaction. The caller
owns the commit; a ``rollback()`` between any two writes leaves zero
rows behind, satisfying the atomicity contract.

This module also carries the thin ``daily_summary`` persistence helper
(:class:`DailySummaryRepository`) used by the publish flow: a single
``upsert_for_date`` method (``INSERT … ON CONFLICT (summary_date)
DO UPDATE … RETURNING id``) so the use case has one obvious entry
point. The unique target is the ``summary_date`` ``UNIQUE`` constraint;
a new generation for an already-published date is an explicit
overwrite, not a separate row — the audit history lives in
``daily_summary_generation_attempt``, not in ``daily_summary``.

Failure / cancellation paths
============================

The publish use case handles the **success** path. When the summarizer
decides the attempt has failed or has been cancelled, it
calls :meth:`DailySummaryAttemptRepository.mark_failed` /
``mark_cancelled`` / ``mark_timed_out`` directly. Those terminal
helpers **do not** touch ``daily_summary``; a previous successful
summary for the same date is therefore preserved verbatim — exactly
what the product brief asks for: a failure or cancellation only
terminates the attempt and never deletes an already-published summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.orm import Session

from src.models.daily_summary import DailySummary
from src.models.daily_summary_attempt import DailySummaryGenerationAttempt
from src.orchestration.daily_summary.attempt import (
    ACTIVE_STATUSES,
    DailySummaryAttemptStatus,
)
from src.orchestration.daily_summary.attempt_repository import DailySummaryAttemptRepository

#: Stable fallback ``overall_summary`` for the empty-event day. The
#: summarizer is free to override by supplying a non-empty
#: ``overall_summary`` in the command; this constant is what we use
#: when the caller passes ``""``.
EMPTY_DAY_FALLBACK_TEXT: str = "今日无事件,无需特别关注。"


class AttemptNotInValidStateError(Exception):
    """The attempt cannot transition to ``succeeded``.

    Raised by :func:`publish_daily_summary` when the supplied attempt
    row is already in a terminal state (``succeeded`` /
    ``failed`` / ``cancelled`` / ``timed_out`` / ``superseded``). The
    summarizer treats this as a fatal failure and rolls
    back the surrounding transaction; ``daily_summary`` is **not**
    touched.
    """

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload: dict[str, Any] = dict(payload or {})

    def __repr__(self) -> str:
        return f"AttemptNotInValidStateError({self.payload!r})"


@dataclass(frozen=True)
class PublishDailySummaryCommand:
    """Inputs for the publish use case.

    Attributes:
        summary_date: The date the summary covers (timezone-naive
            ``date`` object).
        attempt_id: The ``DailySummaryGenerationAttempt`` row that
            drove this publication.
        task_run_id: The ``TaskRun`` row bound to the attempt; only
            used to make sure the attempt row points at a valid
            correlation log.
        summary_content_json: Caller-controlled structured payload
            (typically the LLM's parsed response). Recognised keys:

            - ``summary_title`` (``str``): localized title.
            - ``overall_summary`` (``str``): prose body; empty string
              triggers :data:`EMPTY_DAY_FALLBACK_TEXT`.
            - ``subject_sections`` (``list[dict]``): per-subject
              roll-up; stored verbatim.
            - ``attention_items`` (``list[dict]``): operator-facing
              attention list; stored verbatim.
            - ``events_count`` (``int``): ``len(events)`` for the day;
              drives the empty-day fallback.
            - ``provider_id`` (``int | None``): provider FK.
            - ``provider_name_snapshot`` (``str | None``):
              provider's display name at generation time.
    """

    summary_date: date
    attempt_id: int
    task_run_id: int
    summary_content_json: dict[str, Any]


@dataclass(frozen=True)
class PublishDailySummaryOutcome:
    """Result of a successful :func:`publish_daily_summary` call.

    Attributes:
        summary_id: The ``daily_summary.id`` that was upserted.
        attempt_status: The attempt row's status after the call
            (``SUCCEEDED`` on the happy path).
    """

    summary_id: int
    attempt_status: DailySummaryAttemptStatus


# ---------------------------------------------------------------------------
# Persistence helper (``daily_summary`` upsert)
# ---------------------------------------------------------------------------


class DailySummaryRepository:
    """SQLAlchemy bridge for ``daily_summary``.

    Instances are cheap — they hold only the ``Session``. Use one per
    task run / request / unit-test transaction; do not share across
    threads because ``Session`` is not thread-safe.
    """

    def __init__(self, db_session: Session) -> None:
        self._db = db_session

    # ------------------------------------------------------------------
    # Upsert (publish path)
    # ------------------------------------------------------------------

    def upsert_for_date(
        self,
        *,
        summary_date: date,
        summary_title: str,
        overall_summary: str,
        subject_sections_json: list[dict[str, Any]] | None,
        attention_items_json: list[dict[str, Any]] | None,
        event_count: int,
        provider_id: int | None,
        provider_name_snapshot: str | None,
    ) -> int:
        """Insert or update the ``daily_summary`` row for ``summary_date``.

        The insert uses
        ``INSERT … ON CONFLICT (summary_date) DO UPDATE … RETURNING id``.
        The row is added to the caller's session but **not** committed;
        the caller owns the transaction so the upsert, the attempt state
        transition and the outbox enrollment share one commit.

        Args:
            summary_date: The date the summary covers.
            summary_title: Caller-supplied title (already localized).
            overall_summary: The prose body for the day.
            subject_sections_json: Per-subject roll-up; ``None`` when
                the summarizer had no events to map.
            attention_items_json: Operator-facing attention list.
            event_count: ``len(events)`` for the day; ``0`` for
                the empty-day fallback path.
            provider_id: The provider that produced the text; may be
                ``None`` when the caller short-circuited the LLM.
            provider_name_snapshot: The provider's display name at
                generation time; preserved separately from the FK
                because providers may be deleted.

        Returns:
            The ``id`` of the upserted ``daily_summary`` row.
        """
        now = datetime.now(tz=timezone.utc)
        values: dict[str, Any] = {
            "summary_date": summary_date,
            "summary_title": summary_title,
            "overall_summary": overall_summary,
            "subject_sections_json": subject_sections_json,
            "attention_items_json": attention_items_json,
            "event_count": event_count,
            "provider_id": provider_id,
            "provider_name_snapshot": provider_name_snapshot,
            "generated_at": now,
        }
        update_set: dict[str, Any] = {
            "summary_title": values["summary_title"],
            "overall_summary": values["overall_summary"],
            "subject_sections_json": values["subject_sections_json"],
            "attention_items_json": values["attention_items_json"],
            "event_count": values["event_count"],
            "provider_id": values["provider_id"],
            "provider_name_snapshot": values["provider_name_snapshot"],
            "generated_at": values["generated_at"],
        }

        stmt = (
            postgresql_insert(DailySummary)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[DailySummary.summary_date],
                set_=update_set,
            )
            .returning(DailySummary.id)
        )
        summary_id = self._db.execute(stmt).scalar_one()
        self._db.flush()
        return int(summary_id)


# ---------------------------------------------------------------------------
# Use case
# ---------------------------------------------------------------------------


def publish_daily_summary(
    db: Session,
    cmd: PublishDailySummaryCommand,
) -> PublishDailySummaryOutcome:
    """Atomically publish a successful daily summary.

    Both writes happen in the **caller's** transaction. The caller
    MUST commit; a ``rollback()`` between any two writes leaves zero
    rows behind.

    Algorithm
    ---------

    1. Load the attempt row via the attempt repository. Verify its
       status is one of :data:`ACTIVE_STATUSES`. When it is
       not, raise :class:`AttemptNotInValidStateError` so the caller
       rolls back; ``daily_summary`` is **not** touched.
    2. Upsert ``daily_summary`` for ``cmd.summary_date`` via
       :class:`DailySummaryRepository`. The ``id`` of the upserted row
       is the ``summary_id``.
    3. Transition the attempt ``→ succeeded`` via the repository's
       state-machine guard (``mark_succeeded``). The helper stamps
       ``finished_at`` and clears residue ``error_type`` /
       ``last_error`` / ``failure_reason`` columns.
    4. Return :class:`PublishDailySummaryOutcome`.

    Args:
        db: Caller-owned SQLAlchemy session. The use case never
            commits or rolls back; that is the caller's job.
        cmd: The publish command.

    Returns:
        :class:`PublishDailySummaryOutcome` summarising the upserted
        row and the new attempt status.

    Raises:
        :class:`AttemptNotInValidStateError`: the attempt is not in a
            state that may transition to ``succeeded`` (terminal
            state, or unknown state). The caller MUST roll back.
        :class:`ValueError`: ``cmd.task_run_id`` is ``None`` /
            inconsistent with the attempt row.
    """
    attempt_repo = DailySummaryAttemptRepository(db)
    summary_repo = DailySummaryRepository(db)

    # Step 1: validate the attempt state. ``_load_attempt_for_publish``
    # raises ``AttemptNotInValidStateError`` when the row is missing or
    # in a state from which ``→ succeeded`` is not legal.
    attempt = _load_attempt_for_publish(attempt_repo, cmd.attempt_id)
    if int(attempt.task_run_id or 0) != int(cmd.task_run_id):
        # The caller's correlation log does not match the attempt's
        # ``task_run_id`` — treat as a programmer error rather than a
        # silent corruption.
        raise ValueError(
            f"attempt {cmd.attempt_id} is bound to task_run_id="
            f"{attempt.task_run_id}, but cmd.task_run_id={cmd.task_run_id}"
        )

    # Step 2: upsert ``daily_summary``. Done before the attempt state
    # transition so the consumer can read the row even if the
    # subsequent steps raise (the caller will roll back, but the row
    # is INSERTed in the same tx and disappears with the rollback).
    summary_id = _upsert_summary(summary_repo, cmd)

    # Step 3: transition the attempt ``→ succeeded``. The helper
    # returns ``None`` only on a TOCTOU race where a parallel
    # finalizer already moved the row to a terminal state; in that
    # case we MUST abort and let the caller roll back the upsert.
    finalised = attempt_repo.mark_succeeded(cmd.attempt_id)
    if finalised is None:
        raise AttemptNotInValidStateError(
            f"attempt {cmd.attempt_id} could not be transitioned to 'succeeded'",
            payload={
                "attempt_id": cmd.attempt_id,
                "summary_date": cmd.summary_date.isoformat(),
            },
        )

    return PublishDailySummaryOutcome(
        summary_id=summary_id,
        attempt_status=DailySummaryAttemptStatus(finalised.status),
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _load_attempt_for_publish(
    attempt_repo: DailySummaryAttemptRepository,
    attempt_id: int,
) -> DailySummaryGenerationAttempt:
    """Return the attempt row, asserting the state is active.

    Raises :class:`AttemptNotInValidStateError` when the row is
    missing or already in a terminal state. The publish use case
    requires the attempt to be in one of :data:`ACTIVE_STATUSES` so
    the state-machine guard in :meth:`DailySummaryAttemptRepository.mark_succeeded`
    will accept the transition.
    """
    from sqlalchemy import select

    from src.models.daily_summary_attempt import DailySummaryGenerationAttempt

    db = attempt_repo.session
    stmt = (
        select(DailySummaryGenerationAttempt)
        .where(DailySummaryGenerationAttempt.id == attempt_id)
        .execution_options(populate_existing=True)
    )
    attempt = db.execute(stmt).scalars().first()
    if attempt is None:
        raise AttemptNotInValidStateError(
            f"attempt {attempt_id} does not exist",
            payload={"attempt_id": attempt_id},
        )
    if attempt.status not in {status.value for status in ACTIVE_STATUSES}:
        raise AttemptNotInValidStateError(
            f"attempt {attempt_id} is in state '{attempt.status}', "
            f"which cannot transition to 'succeeded'",
            payload={
                "attempt_id": attempt_id,
                "current_status": attempt.status,
                "expected_statuses": sorted(s.value for s in ACTIVE_STATUSES),
            },
        )
    return attempt


def _upsert_summary(
    summary_repo: DailySummaryRepository,
    cmd: PublishDailySummaryCommand,
) -> int:
    """Map the command's JSON payload onto the model columns and upsert."""
    content = cmd.summary_content_json
    overall = str(content.get("overall_summary") or "")
    if cmd.summary_content_json.get("events_count", 0) == 0 and not overall:
        # Empty-event day: use the stable fallback text. The
        # summarizer can override by supplying a non-empty
        # ``overall_summary``.
        overall = EMPTY_DAY_FALLBACK_TEXT
    return summary_repo.upsert_for_date(
        summary_date=cmd.summary_date,
        summary_title=str(content.get("summary_title") or ""),
        overall_summary=overall,
        subject_sections_json=content.get("subject_sections"),
        attention_items_json=content.get("attention_items"),
        event_count=int(content.get("events_count") or 0),
        provider_id=content.get("provider_id"),
        provider_name_snapshot=content.get("provider_name_snapshot"),
    )


__all__ = [
    "EMPTY_DAY_FALLBACK_TEXT",
    "AttemptNotInValidStateError",
    "DailySummaryRepository",
    "PublishDailySummaryCommand",
    "PublishDailySummaryOutcome",
    "publish_daily_summary",
]
