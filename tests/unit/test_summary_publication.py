"""PostgreSQL unit tests for the daily-summary publication use case (Todo 16).

These tests use the ``pg_db`` fixture from ``tests/conftest.py`` — the
schema is built once per run by ``alembic upgrade head`` and every test
rolls back through the outer-transaction mechanism, so each test stands
on a clean baseline without per-test ``create_all`` cost.

They exercise :func:`publish_daily_summary` against the full model
surface (``daily_summary``, ``daily_summary_generation_attempt``,
``task_run``, ``task_delivery``) and verify the atomicity contract —
the two writes (upsert summary + finalise attempt) share one
transaction, so a ``rollback()`` leaves zero rows behind.

PostgreSQL-specific concurrency / deadlock / JSONB semantics live in
``tests/integration/test_summary_publication_postgres.py``.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import pytest
from sqlalchemy.orm import Session

from src.models.daily_summary import DailySummary
from src.models.daily_summary_attempt import DailySummaryGenerationAttempt
from src.models.task_delivery import TaskDelivery as DeliveryRow
from src.models.task_run import TaskRun
from src.orchestration.summary_attempt.repository import DailySummaryAttemptRepository
from src.orchestration.summary_attempt.state_machine import DailySummaryAttemptStatus
from src.orchestration.summary_publication import (
    EMPTY_DAY_FALLBACK_TEXT,
    AttemptNotInValidStateError,
    PublishDailySummaryCommand,
    publish_daily_summary,
)

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _new_task_run(db: Session, *, task_type: str = "daily_summary_generation") -> TaskRun:
    """Insert a minimal ``TaskRun`` and commit so it has a server-assigned id."""
    task_run = TaskRun(task_type=task_type, status="running")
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
    """Insert a ``daily_summary_generation_attempt`` in ``running`` state."""
    now = datetime.now(tz=timezone.utc)
    attempt = DailySummaryGenerationAttempt(
        summary_date=target,
        attempt_no=attempt_no,
        status=DailySummaryAttemptStatus.RUNNING.value,
        task_run_id=task_run_id,
        triggered_by="unit",
        started_at=now,
        claimed_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(attempt)
    db.commit()
    db.refresh(attempt)
    return attempt


def _sample_content(
    db: Session,
    *,
    events_count: int = 3,
    overall: str = "今日整体平稳。",
    title: str = "家庭日报 2026-09-02",
) -> dict[str, Any]:
    """Build a sample ``summary_content_json`` payload.

    Creates (and commits) a real ``LLMProvider`` row so the FK on
    ``daily_summary.provider_id`` resolves on PostgreSQL.
    """
    from src.models.llm_provider import LLMProvider

    provider = LLMProvider(
        provider_name="openai-compatible-test",
        provider_type="qa_provider",
        api_base_url="https://example.com/v1",
        api_key="dummy",
        model_name="gpt-4o-mini",
        enabled=True,
        supports_qa=True,
        is_default_qa=True,
    )
    db.add(provider)
    db.commit()
    db.refresh(provider)

    return {
        "summary_title": title,
        "overall_summary": overall,
        "subject_sections": [
            {"subject_key": "cat", "items": [{"title": "跳上桌子"}]},
        ],
        "attention_items": [
            {"title": "门口有人停留 5 分钟"},
        ],
        "events_count": events_count,
        "provider_id": int(provider.id),
        "provider_name_snapshot": "openai-compatible-test",
    }


def _cmd(
    db_session: Session,
    attempt: DailySummaryGenerationAttempt,
    task_run_id: int,
    *,
    content: dict[str, Any] | None = None,
) -> PublishDailySummaryCommand:
    """Build a ``PublishDailySummaryCommand`` for ``attempt``."""
    return PublishDailySummaryCommand(
        summary_date=attempt.summary_date,
        attempt_id=attempt.id,
        task_run_id=task_run_id,
        summary_content_json=content if content is not None else _sample_content(db_session),
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_publish_succeeds_atomically(pg_db: Session) -> None:
    """The atomic write produces one summary + one succeeded attempt."""
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))

    outcome = publish_daily_summary(pg_db, _cmd(pg_db, attempt, task_run.id))
    pg_db.commit()

    assert outcome.summary_id > 0
    assert outcome.attempt_status == DailySummaryAttemptStatus.SUCCEEDED

    summary = pg_db.query(DailySummary).filter(DailySummary.summary_date == date(2026, 9, 2)).one()
    assert summary.id == outcome.summary_id
    assert summary.overall_summary == "今日整体平稳。"
    assert summary.event_count == 3

    finalised_attempt = (
        pg_db.query(DailySummaryGenerationAttempt)
        .filter(DailySummaryGenerationAttempt.id == attempt.id)
        .one()
    )
    assert finalised_attempt.status == DailySummaryAttemptStatus.SUCCEEDED.value
    assert finalised_attempt.finished_at is not None
    assert finalised_attempt.failure_reason is None

    assert pg_db.query(DeliveryRow).count() == 0
    assert pg_db.query(TaskRun).count() == 1  # the attempt's bound log only


def test_publish_upserts_existing_summary_for_same_date(pg_db: Session) -> None:
    """A second publish for the same date updates the row in place."""
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))

    first_outcome = publish_daily_summary(pg_db, _cmd(pg_db, attempt, task_run.id))
    pg_db.commit()
    first_id = first_outcome.summary_id
    first_generated_at = (
        pg_db.query(DailySummary)
        .filter(DailySummary.summary_date == date(2026, 9, 2))
        .one()
        .generated_at
    )

    # A fresh attempt for the same date — simulates the operator
    # clicking "re-generate" after the first one succeeded.
    second_attempt = _new_running_attempt(
        pg_db,
        task_run_id=task_run.id,
        target=date(2026, 9, 2),
        attempt_no=2,
    )
    new_content = _sample_content(pg_db, events_count=5, overall="已更新。", title="家庭日报 v2")
    second_outcome = publish_daily_summary(
        pg_db,
        _cmd(
            pg_db,
            second_attempt,
            task_run.id,
            content=new_content,
        ),
    )
    pg_db.commit()

    # Same row id — the upsert is keyed on ``summary_date``.
    assert second_outcome.summary_id == first_id

    rows = pg_db.query(DailySummary).filter(DailySummary.summary_date == date(2026, 9, 2)).all()
    assert len(rows) == 1
    assert rows[0].id == first_id
    assert rows[0].overall_summary == "已更新。"
    assert rows[0].event_count == 5
    # generated_at is refreshed on every publish.
    assert rows[0].generated_at >= first_generated_at


def test_publish_with_empty_events_count_still_succeeds(pg_db: Session) -> None:
    """Empty-event day still upserts the summary via the stable fallback."""
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))
    content = _sample_content(pg_db, events_count=0)
    content["overall_summary"] = ""  # trigger the stable fallback path

    publish_daily_summary(
        pg_db,
        _cmd(
            pg_db,
            attempt,
            task_run.id,
            content=content,
        ),
    )
    pg_db.commit()

    summary = pg_db.query(DailySummary).filter(DailySummary.summary_date == date(2026, 9, 2)).one()
    assert summary.event_count == 0
    # Stable fallback text fills in when the caller passes empty.
    assert summary.overall_summary == EMPTY_DAY_FALLBACK_TEXT


# ---------------------------------------------------------------------------
# State-machine rejections
# ---------------------------------------------------------------------------


def test_publish_rejects_attempt_in_terminal_failure_state(pg_db: Session) -> None:
    """An already-cancelled attempt raises and leaves no summary."""
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))
    attempt_repo = DailySummaryAttemptRepository(pg_db)
    assert attempt_repo.mark_cancelled(attempt.id, last_error="unit cancel") is not None
    pg_db.commit()

    with pytest.raises(AttemptNotInValidStateError) as excinfo:
        publish_daily_summary(pg_db, _cmd(pg_db, attempt, task_run.id))
    assert "cancelled" in str(excinfo.value)
    assert excinfo.value.payload["current_status"] == "cancelled"

    # No summary was written and the attempt is still cancelled (we did
    # not commit the failed publish transaction).
    assert pg_db.query(DailySummary).count() == 0
    assert pg_db.query(DeliveryRow).count() == 0


def test_publish_rejects_attempt_in_superseded_state(pg_db: Session) -> None:
    """An attempt already marked ``superseded`` cannot transition to ``succeeded``."""
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))
    attempt_repo = DailySummaryAttemptRepository(pg_db)
    assert attempt_repo.mark_superseded(attempt.id) is not None
    pg_db.commit()

    with pytest.raises(AttemptNotInValidStateError) as excinfo:
        publish_daily_summary(pg_db, _cmd(pg_db, attempt, task_run.id))
    assert excinfo.value.payload["current_status"] == "superseded"
    assert pg_db.query(DailySummary).count() == 0


def test_publish_rejects_attempt_already_succeeded(pg_db: Session) -> None:
    """A second publish for an already-``succeeded`` attempt is rejected.

    The state-machine guard ``running → succeeded`` is the only legal
    edge, so re-running the use case after success must raise rather
    than silently overwrite the previous result.
    """
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))

    publish_daily_summary(pg_db, _cmd(pg_db, attempt, task_run.id))
    pg_db.commit()

    # After the first call the attempt is in ``succeeded``; a second
    # call must reject.
    with pytest.raises(AttemptNotInValidStateError) as excinfo:
        publish_daily_summary(pg_db, _cmd(pg_db, attempt, task_run.id))
    assert excinfo.value.payload["current_status"] == "succeeded"


def test_publish_rejects_missing_attempt(pg_db: Session) -> None:
    """A non-existent attempt id raises ``AttemptNotInValidStateError``."""
    with pytest.raises(AttemptNotInValidStateError) as excinfo:
        publish_daily_summary(
            pg_db,
            PublishDailySummaryCommand(
                summary_date=date(2026, 9, 2),
                attempt_id=99999,
                task_run_id=1,
                summary_content_json=_sample_content(pg_db),
            ),
        )
    assert "does not exist" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Transactional contract
# ---------------------------------------------------------------------------


def test_publish_rollback_leaves_no_summary_or_attempt(
    pg_db: Session,
) -> None:
    """A rollback after publish discards every write.

    The ``pg_db`` fixture wraps every test in an outer BEGIN that the
    fixture rolls back at teardown. The contract under test: the two
    writes (upsert summary + finalise attempt) share one transaction,
    so a single ``rollback()`` discards every write — the rows are
    visible only after an explicit ``commit()``. The fixture's outer
    BEGIN means the setup rows live
    in the same transaction as the publish writes here, so on rollback
    everything disappears together; we therefore verify the publish
    writes vanish (the use case guarantee) rather than asserting a
    "setup stays / publish disappears" split.
    """
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))

    publish_daily_summary(
        pg_db,
        _cmd(pg_db, attempt, task_run.id),
    )
    assert pg_db.query(DailySummary).count() == 1

    pg_db.rollback()
    pg_db.expire_all()

    assert pg_db.query(DailySummary).count() == 0
    assert pg_db.query(DeliveryRow).count() == 0
    assert pg_db.query(DailySummaryGenerationAttempt).count() == 0
    assert pg_db.query(TaskRun).count() == 0


def test_publish_value_error_when_task_run_id_mismatches_attempt(
    pg_db: Session,
) -> None:
    """The use case refuses a command whose ``task_run_id`` does not match."""
    task_run = _new_task_run(pg_db)
    attempt = _new_running_attempt(pg_db, task_run_id=task_run.id, target=date(2026, 9, 2))
    bogus_task_run_id = task_run.id + 999

    with pytest.raises(ValueError, match="task_run_id"):
        publish_daily_summary(
            pg_db,
            _cmd(pg_db, attempt, bogus_task_run_id, content={"provider_id": None}),
        )
    pg_db.rollback()

    assert pg_db.query(DailySummary).count() == 0
    assert pg_db.query(DeliveryRow).count() == 0
