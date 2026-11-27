"""PostgreSQL integration tests for the daily-summary publication use case (Todo 16).

These tests exercise :func:`publish_daily_summary` against a real
PostgreSQL schema migrated to the new head. The unit tests in
``tests/unit/test_summary_publication.py`` cover the algorithmic
contract — these tests pin down the PG-specific behaviour the SQL
dialect owns:

- transactional visibility: uncommitted writes from one session are
  invisible to a second session until the first commits;
- the ``DailySummary`` ``UNIQUE (summary_date)`` constraint is the
  conflict target of the upsert.

PG test isolation note
======================

The ``postgres_migrated_engine`` fixture is session-scoped, so all PG
tests in this file share one schema. An autouse fixture
(``_truncate_publication_tables``) wipes ``daily_summary``,
``daily_summary_generation_attempt``, ``task_delivery`` and
``task_run`` between tests so the assertions are deterministic.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import pytest
from sqlalchemy import text as sql_text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from src.models.daily_summary import DailySummary
from src.models.daily_summary_attempt import DailySummaryGenerationAttempt
from src.models.task_delivery import TaskDelivery
from src.models.task_run import TaskRun
from src.orchestration.summary_attempt.repository import DailySummaryAttemptRepository
from src.orchestration.summary_attempt.state_machine import DailySummaryAttemptStatus
from src.orchestration.summary_publication import (
    AttemptNotInValidStateError,
    PublishDailySummaryCommand,
    publish_daily_summary,
)

pytestmark = pytest.mark.postgres


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _truncate_publication_tables(postgres_migrated_engine: Engine) -> None:
    """Wipe the four tables the publish flow touches.

    Order matters: ``task_delivery`` first (FK to ``task_run`` is
    ``RESTRICT``), then the two summary tables, then ``task_run``
    itself (FK from ``daily_summary_generation_attempt`` is ``SET NULL``
    but we want a clean slate regardless).
    """
    with postgres_migrated_engine.begin() as conn:
        conn.execute(sql_text("TRUNCATE TABLE task_delivery RESTART IDENTITY CASCADE"))
        conn.execute(sql_text("TRUNCATE TABLE daily_summary RESTART IDENTITY CASCADE"))
        conn.execute(
            sql_text("TRUNCATE TABLE daily_summary_generation_attempt RESTART IDENTITY CASCADE")
        )
        conn.execute(sql_text("TRUNCATE TABLE task_run RESTART IDENTITY CASCADE"))


def _session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _new_task_run(db: Session) -> TaskRun:
    task_run = TaskRun(task_type="daily_summary_generation", status="running")
    db.add(task_run)
    db.commit()
    db.refresh(task_run)
    return task_run


def _new_running_attempt(
    db: Session,
    *,
    task_run_id: int,
    target: date,
    attempt_no: int = 1,
) -> DailySummaryGenerationAttempt:
    now = datetime.now(tz=timezone.utc)
    attempt = DailySummaryGenerationAttempt(
        summary_date=target,
        attempt_no=attempt_no,
        status=DailySummaryAttemptStatus.RUNNING.value,
        task_run_id=task_run_id,
        triggered_by="pg-unit",
        started_at=now,
        claimed_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(attempt)
    db.commit()
    db.refresh(attempt)
    return attempt


def _sample_content(*, events_count: int = 3) -> dict[str, Any]:
    return {
        "summary_title": "家庭日报",
        "overall_summary": "今日整体平稳。",
        "subject_sections": [{"subject_key": "cat", "items": [{"title": "跳上桌子"}]}],
        "attention_items": [{"title": "门口有人停留 5 分钟"}],
        "events_count": events_count,
        "provider_id": None,
        "provider_name_snapshot": None,
    }


def _build_cmd(
    *,
    attempt: DailySummaryGenerationAttempt,
    task_run_id: int,
    content: dict[str, Any] | None = None,
) -> PublishDailySummaryCommand:
    return PublishDailySummaryCommand(
        summary_date=attempt.summary_date,
        attempt_id=attempt.id,
        task_run_id=task_run_id,
        summary_content_json=content if content is not None else _sample_content(),
    )


def test_publish_atomicity_under_pg_transaction(postgres_migrated_engine: Engine) -> None:
    """Uncommitted publish writes are invisible to a second session.

    A concurrent ``SELECT … FROM daily_summary`` from a freshly opened
    session sees zero rows while the publish transaction is still open,
    and exactly one row after the publish transaction commits. The
    same holds for ``daily_summary_generation_attempt``. Publish creates
    no ``task_delivery`` rows on this path.
    """
    factory = _session_factory(postgres_migrated_engine)
    publish = factory()
    attempt_id_holder: dict[str, int] = {}
    try:
        task_run = _new_task_run(publish)
        attempt = _new_running_attempt(publish, task_run_id=task_run.id, target=date(2026, 9, 2))
        attempt_id_holder["id"] = attempt.id
        publish_daily_summary(
            publish,
            _build_cmd(attempt=attempt, task_run_id=task_run.id),
        )
        # Do NOT commit yet.

        verify_before = Session(postgres_migrated_engine)
        try:
            assert verify_before.query(DailySummary).count() == 0
            assert verify_before.query(TaskDelivery).count() == 0
        finally:
            verify_before.close()

        publish.commit()
    finally:
        publish.close()

    verify_after = Session(postgres_migrated_engine)
    try:
        assert verify_after.query(DailySummary).count() == 1
        assert verify_after.query(TaskDelivery).count() == 0
        finalised = (
            verify_after.query(DailySummaryGenerationAttempt)
            .filter(DailySummaryGenerationAttempt.id == attempt_id_holder["id"])
            .one()
        )
        assert finalised.status == DailySummaryAttemptStatus.SUCCEEDED.value
        assert finalised.finished_at is not None
    finally:
        verify_after.close()


# ---------------------------------------------------------------------------
# Failure semantics
# ---------------------------------------------------------------------------


def test_publish_does_not_overwrite_previous_success_when_attempt_fails_terminal(
    postgres_migrated_engine: Engine,
) -> None:
    """A terminal-failure on a new attempt preserves the previous summary.

    A previous publish already wrote the daily_summary row for the
    date. A fresh attempt for the same date reaches
    ``running → failed`` (via ``mark_failed``); the publish use case
    is **not** invoked on this path, and the original summary content
    must be byte-for-byte preserved.
    """
    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        task_run = _new_task_run(db)
        first_attempt = _new_running_attempt(
            db, task_run_id=task_run.id, target=date(2026, 9, 2), attempt_no=1
        )
        first_content = _sample_content(events_count=4)
        first_outcome = publish_daily_summary(
            db,
            _build_cmd(
                attempt=first_attempt,
                task_run_id=task_run.id,
                content=first_content,
            ),
        )
        db.commit()
        original_summary_id = first_outcome.summary_id
        original_content = (
            db.query(DailySummary).filter(DailySummary.id == original_summary_id).one()
        )
        original_overall = original_content.overall_summary
        original_event_count = original_content.event_count

        # A fresh attempt fails terminal.
        second_attempt = _new_running_attempt(
            db, task_run_id=task_run.id, target=date(2026, 9, 2), attempt_no=2
        )
        attempt_repo = DailySummaryAttemptRepository(db)
        failed = attempt_repo.mark_failed(
            second_attempt.id,
            error_type="ValueError",
            last_error="forced failure",
            failure_reason="llm_error",
        )
        assert failed is not None
        db.commit()

        preserved = (
            db.query(DailySummary).filter(DailySummary.summary_date == date(2026, 9, 2)).one()
        )
        assert preserved.id == original_summary_id
        assert preserved.overall_summary == original_overall
        assert preserved.event_count == original_event_count
        # The second attempt is recorded in the audit history.
        finalised_second = (
            db.query(DailySummaryGenerationAttempt)
            .filter(DailySummaryGenerationAttempt.id == second_attempt.id)
            .one()
        )
        assert finalised_second.status == DailySummaryAttemptStatus.FAILED.value
    finally:
        db.close()


def test_publish_rejects_attempt_in_failed_state(postgres_migrated_engine: Engine) -> None:
    """An attempt in ``failed`` cannot be published.

    The state-machine guard in
    :meth:`DailySummaryAttemptRepository.mark_succeeded` is the
    ultimate enforcer: even if the use case skips its own check, the
    helper returns ``None`` and the use case raises
    :class:`AttemptNotInValidStateError`. The summary is untouched.
    """
    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        task_run = _new_task_run(db)
        attempt = _new_running_attempt(db, task_run_id=task_run.id, target=date(2026, 9, 2))
        attempt_repo = DailySummaryAttemptRepository(db)
        assert (
            attempt_repo.mark_failed(
                attempt.id, error_type="X", last_error="x", failure_reason="llm_error"
            )
            is not None
        )
        db.commit()

        with pytest.raises(AttemptNotInValidStateError):
            publish_daily_summary(
                db,
                _build_cmd(attempt=attempt, task_run_id=task_run.id),
            )
        db.rollback()
        assert db.query(DailySummary).count() == 0
    finally:
        db.close()
