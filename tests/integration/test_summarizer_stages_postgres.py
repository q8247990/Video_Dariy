"""PostgreSQL integration tests for the daily-summary pipeline decomposition (Todo 19).

白盒测试：直接调用内部 stage 函数/类，断言绑定实现细节，随实现重构，不作为接口契约回归基线。

These tests exercise the staged helpers in :mod:`src.services.summarizer`
against a real PostgreSQL schema migrated to the new head. They
cover the PG-specific behaviour the unit tests in
``tests/unit/test_summarizer_stages.py`` cannot:

* the per-date active-attempt partial unique index — the second
  ``claim_attempt`` for the same date returns the existing row
  (``created=False``) on PG, not just a Python-level
  ``return None``;
* the publish use case (Todo 16) combined into one transaction with
  the attempt ``→ succeeded``
  transition — a previous successful ``daily_summary`` is
  overwritten, but a previously successful ``daily_summary`` from
  a *prior* attempt is preserved when a *new* attempt fails;
* the cancellation path — the attempt is flipped
  ``→ cancelled`` via the Todo 15 state machine guard while the
  prior successful ``daily_summary`` row stays intact (this is
  the "duplicate finalize keeps previous good summary"
  assertion);
* the schedule one-shot gate (``has_generation_attempt_or_summary``):
  only a published summary or an attempt row (active or terminal)
  skips the scheduled dispatch — a bare TaskRun never does;
* ``claim.created`` honoured by the pipeline: a losing run finalizes
  its own TaskRun as SKIPPED (never SUCCESS) and never touches the
  winner's attempt.

The PG isolation contract (one ``vd_test_<uuid>`` schema per
``pytest`` run, ``DROP SCHEMA … CASCADE`` at the end) is provided
by ``tests/conftest.py``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Any

import pytest
from sqlalchemy import text as sql_text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

import src.models  # noqa: F401  (registers every model on Base.metadata)
from src.models.daily_summary import DailySummary
from src.models.daily_summary_attempt import DailySummaryGenerationAttempt
from src.models.llm_provider import LLMProvider
from src.models.task_run import TaskRun
from src.orchestration.summary_attempt.repository import DailySummaryAttemptRepository
from src.orchestration.summary_attempt.state_machine import DailySummaryAttemptStatus
from src.orchestration.summary_publication import (
    PublishDailySummaryCommand,
    publish_daily_summary,
)
from src.services.summarizer import (
    claim_attempt,
    has_generation_attempt_or_summary,
    mark_cancelled,
    mark_failed,
)

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_emitted_event_ids() -> None:
    return None


@pytest.fixture(autouse=True)
def _truncate_summarizer_tables(postgres_migrated_engine: Engine) -> None:
    """Wipe the four tables the summarizer stages touch (in FK-safe order)."""
    with postgres_migrated_engine.begin() as conn:
        conn.execute(sql_text("TRUNCATE TABLE task_delivery RESTART IDENTITY CASCADE"))
        conn.execute(sql_text("TRUNCATE TABLE daily_summary RESTART IDENTITY CASCADE"))
        conn.execute(
            sql_text("TRUNCATE TABLE daily_summary_generation_attempt RESTART IDENTITY CASCADE")
        )
        conn.execute(sql_text("TRUNCATE TABLE task_run RESTART IDENTITY CASCADE"))


def _session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _seed_qa_provider(db: Session) -> None:
    db.add(
        LLMProvider(
            provider_name="qa-default",
            provider_type="qa_provider",
            api_base_url="https://example.com/v1",
            api_key="dummy-key",
            model_name="gpt-4o-mini",
            timeout_seconds=30,
            retry_count=1,
            enabled=True,
            supports_qa=True,
            is_default_qa=True,
            supports_vision=False,
            is_default_vision=False,
        )
    )
    db.commit()


def _seed_task_run(db: Session) -> TaskRun:
    task_run = TaskRun(task_type="daily_summary_generation", status="running")
    db.add(task_run)
    db.commit()
    db.refresh(task_run)
    return task_run


def _seed_running_attempt(
    db: Session,
    *,
    task_run_id: int,
    target: date,
    attempt_no: int = 1,
    status: str = DailySummaryAttemptStatus.RUNNING.value,
) -> DailySummaryGenerationAttempt:
    now = datetime.now(tz=timezone.utc)
    attempt = DailySummaryGenerationAttempt(
        summary_date=target,
        attempt_no=attempt_no,
        status=status,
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


def _sample_content(
    *,
    events_count: int = 3,
    overall: str = "今日整体平稳。",
    title: str = "家庭日报 PG",
) -> dict[str, Any]:
    return {
        "summary_title": title,
        "overall_summary": overall,
        "subject_sections": [{"subject_name": "爸爸", "summary": "在客厅"}],
        "attention_items": [{"title": "门口有人停留 5 分钟"}],
        "events_count": events_count,
        "provider_id": 1,
        "provider_name_snapshot": "qa-default",
    }


# ---------------------------------------------------------------------------
# Attempt lifecycle (PG-specific partial unique index)
# ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_pg_partial_unique_index_serialises_active_attempts(
    postgres_migrated_engine: Engine,
) -> None:
    """Two ``INSERT … ON CONFLICT DO NOTHING`` for the same date cannot both win."""
    factory = _session_factory(postgres_migrated_engine)
    db_a = factory()
    try:
        task_run = _seed_task_run(db_a)
        repo_a = DailySummaryAttemptRepository(db_a)
        outcome_a = claim_attempt(
            repo_a,
            summary_date=date(2026, 9, 2),
            triggered_by="pg-unit",
            task_run_id=int(task_run.id),
        )
        db_a.commit()
        assert outcome_a.created is True
        first_attempt_id = int(outcome_a.attempt.id)
    finally:
        db_a.close()

    db_b = factory()
    try:
        task_run = _seed_task_run(db_b)
        repo_b = DailySummaryAttemptRepository(db_b)
        outcome_b = claim_attempt(
            repo_b,
            summary_date=date(2026, 9, 2),
            triggered_by="pg-unit",
            task_run_id=int(task_run.id),
        )
        db_b.commit()
        assert outcome_b.created is False
        assert int(outcome_b.attempt.id) == first_attempt_id
    finally:
        db_b.close()


# ---------------------------------------------------------------------------
# Publish + cancel atomicity (preserves prior successful summary)
# ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_pg_publish_then_cancel_keeps_previous_good_summary(
    postgres_migrated_engine: Engine,
) -> None:
    """A successful publish followed by a cancel attempt preserves the prior summary."""
    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        _seed_qa_provider(db)
        task_run = _seed_task_run(db)
        attempt = _seed_running_attempt(db, task_run_id=int(task_run.id), target=date(2026, 9, 2))

        publish_daily_summary(
            db,
            PublishDailySummaryCommand(
                summary_date=date(2026, 9, 2),
                attempt_id=int(attempt.id),
                task_run_id=int(task_run.id),
                summary_content_json=_sample_content(),
            ),
        )
        db.commit()

        rows = db.query(DailySummary).all()
        assert len(rows) == 1
        assert rows[0].overall_summary == "今日整体平稳。"

        # Spawn a *new* attempt for the same date — the previous row
        # is in ``succeeded`` so the partial unique index lets a new
        # row in.
        new_task_run = _seed_task_run(db)
        new_attempt = _seed_running_attempt(
            db,
            task_run_id=int(new_task_run.id),
            target=date(2026, 9, 2),
            attempt_no=2,
        )
        repo = DailySummaryAttemptRepository(db)

        cancelled = mark_cancelled(
            repo, attempt_id=int(new_attempt.id), last_error="operator cancel"
        )
        db.commit()
        assert cancelled is not None
        assert cancelled.status == DailySummaryAttemptStatus.CANCELLED.value

        rows = db.query(DailySummary).all()
        assert len(rows) == 1
        assert rows[0].overall_summary == "今日整体平稳。"
    finally:
        db.close()


@pytest.mark.postgres
def test_pg_failed_attempt_preserves_prior_summary(
    postgres_migrated_engine: Engine,
) -> None:
    """A new ``failed`` attempt never touches a prior successful ``daily_summary``."""
    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        _seed_qa_provider(db)
        task_run = _seed_task_run(db)
        attempt = _seed_running_attempt(db, task_run_id=int(task_run.id), target=date(2026, 9, 2))
        publish_daily_summary(
            db,
            PublishDailySummaryCommand(
                summary_date=date(2026, 9, 2),
                attempt_id=int(attempt.id),
                task_run_id=int(task_run.id),
                summary_content_json=_sample_content(overall="首次成功。"),
            ),
        )
        db.commit()

        new_task_run = _seed_task_run(db)
        new_attempt = _seed_running_attempt(
            db,
            task_run_id=int(new_task_run.id),
            target=date(2026, 9, 2),
            attempt_no=2,
        )
        repo = DailySummaryAttemptRepository(db)
        repo.mark_superseded(int(attempt.id))
        db.commit()

        # The new attempt fails (LLM error) — verify the helper only
        # touches the attempt row, never ``daily_summary``.
        failed = mark_failed(
            repo,
            attempt_id=int(new_attempt.id),
            error_type="RuntimeError",
            last_error="boom",
            failure_reason="llm_error",
        )
        db.commit()
        assert failed is not None
        assert failed.status == DailySummaryAttemptStatus.FAILED.value

        rows = db.query(DailySummary).all()
        assert len(rows) == 1
        assert rows[0].overall_summary == "首次成功。"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# One-shot dispatch — claim race is decided by the partial unique index.
# ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_pg_concurrent_claims_produce_one_active_attempt(
    postgres_migrated_engine: Engine,
) -> None:
    """Two parallel ``claim_attempt`` calls for one date: exactly one ``created=True``.

    This replaces the deleted ``AppRuntimeState`` dispatch-guard race
    test: the per-date partial unique index is now the sole cross-
    process serialization point for the scheduled one-shot.
    """
    factory = _session_factory(postgres_migrated_engine)
    target = date(2026, 9, 2)

    def _worker(_: int) -> bool:
        db = factory()
        try:
            task_run = _seed_task_run(db)
            outcome = claim_attempt(
                DailySummaryAttemptRepository(db),
                summary_date=target,
                triggered_by="pg-unit",
                task_run_id=int(task_run.id),
            )
            db.commit()
            return outcome.created
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(_worker, range(2)))

    assert results.count(True) == 1
    assert results.count(False) == 1

    db = factory()
    try:
        active = (
            db.query(DailySummaryGenerationAttempt)
            .filter(
                DailySummaryGenerationAttempt.summary_date == target,
                DailySummaryGenerationAttempt.status.in_(["claimed", "queued", "running"]),
            )
            .all()
        )
        assert len(active) == 1
    finally:
        db.close()


@pytest.mark.postgres
def test_pg_terminal_attempt_frees_date_slot_for_the_next_claim(
    postgres_migrated_engine: Engine,
) -> None:
    """A crashed generation recovers: terminal attempt → a manual claim wins again."""
    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        target = date(2026, 9, 2)
        repo = DailySummaryAttemptRepository(db)
        task_run = _seed_task_run(db)
        outcome = claim_attempt(
            repo, summary_date=target, triggered_by="manual", task_run_id=int(task_run.id)
        )
        db.commit()
        assert outcome.created is True

        repo.mark_running(int(outcome.attempt.id), events_count=1)
        repo.mark_failed(
            int(outcome.attempt.id),
            error_type="RuntimeError",
            last_error="worker crashed",
            failure_reason="llm_error",
        )
        db.commit()

        retry_task_run = _seed_task_run(db)
        retry = claim_attempt(
            repo,
            summary_date=target,
            triggered_by="manual",
            task_run_id=int(retry_task_run.id),
        )
        db.commit()
        assert retry.created is True
        assert retry.attempt.attempt_no == 2
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Schedule one-shot — has_generation_attempt_or_summary reads ONLY the
# summary / attempt facts (a bare TaskRun never counts).
# ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_pg_has_generation_attempt_or_summary_ignores_bare_task_run(
    postgres_migrated_engine: Engine,
) -> None:
    """A running TaskRun without an attempt no longer blocks the scheduled gate.

    The TaskRun dedupe index serializes dispatches at INSERT time, so
    counting TaskRun rows in the gate was a shadow fact — and counting
    SUCCESS rows blocked re-dispatch forever. Both are gone.
    """
    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        target = date(2026, 9, 2)
        db.add(
            TaskRun(
                task_type="daily_summary_generation",
                task_target_id=None,
                dedupe_key=f"daily_summary_generation|{target.isoformat()}",
                status="running",
                detail_json={"target_date": target.isoformat()},
            )
        )
        db.commit()

        assert has_generation_attempt_or_summary(db, target) is False
    finally:
        db.close()


@pytest.mark.postgres
def test_pg_has_generation_attempt_or_summary_sees_any_attempt(
    postgres_migrated_engine: Engine,
) -> None:
    """Both an active and a terminal attempt skip the scheduled dispatch (no retry storm)."""
    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        active_target = date(2026, 9, 2)
        terminal_target = date(2026, 9, 3)
        task_run = _seed_task_run(db)
        _seed_running_attempt(db, task_run_id=int(task_run.id), target=active_target)
        attempt = _seed_running_attempt(
            db,
            task_run_id=int(task_run.id),
            target=terminal_target,
            status=DailySummaryAttemptStatus.FAILED.value,
        )
        db.refresh(attempt)

        assert has_generation_attempt_or_summary(db, active_target) is True
        assert has_generation_attempt_or_summary(db, terminal_target) is True
        assert has_generation_attempt_or_summary(db, date(2026, 9, 4)) is False
    finally:
        db.close()


# ---------------------------------------------------------------------------
# ``claim.created`` honoured — a duplicate never masquerades as SUCCESS.
# ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_pg_claim_race_loser_finalizes_skipped_and_never_touches_winner(
    postgres_migrated_engine: Engine,
) -> None:
    """``created=False`` loser: own TaskRun SKIPPED (attempt_race), winner attempt untouched.

    The winner's attempt is seeded ``claimed`` so a loser that wrongly
    called ``mark_attempt_running`` would flip it to ``running`` and
    fail this test. ``container=None`` pins "the loser never reaches
    the LLM phase".
    """
    from src.orchestration.pipeline.summarizer import _run_generation_pipeline

    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        target = date(2026, 9, 2)
        winner_task_run = _seed_task_run(db)
        winner = _seed_running_attempt(
            db,
            task_run_id=int(winner_task_run.id),
            target=target,
            status=DailySummaryAttemptStatus.CLAIMED.value,
        )
        loser_task_run = _seed_task_run(db)

        # forced=True skips the pre-check so the loser reaches the claim
        # itself (the deterministic stand-in for the missed pre-check race).
        outcome = _run_generation_pipeline(
            db=db,
            target_date=target,
            queue_task_id=None,
            container=None,
            task_run=loser_task_run,
            forced=True,
        )
        db.commit()

        assert outcome.skipped is True
        assert outcome.skip_reason == "attempt_race"
        assert outcome.attempt_no == winner.attempt_no
        assert outcome.attempt_status == DailySummaryAttemptStatus.CLAIMED.value

        db.refresh(loser_task_run)
        assert loser_task_run.status == "skipped"
        detail = loser_task_run.detail_json or {}
        assert detail["skipped_duplicate"] is True
        assert detail["reason"] == "attempt_race"

        db.refresh(winner)
        assert winner.status == DailySummaryAttemptStatus.CLAIMED.value

        active = (
            db.query(DailySummaryGenerationAttempt)
            .filter(
                DailySummaryGenerationAttempt.summary_date == target,
                DailySummaryGenerationAttempt.status.in_(["claimed", "queued", "running"]),
            )
            .all()
        )
        assert len(active) == 1
    finally:
        db.close()


@pytest.mark.postgres
def test_pg_already_running_fast_path_finalizes_skipped_not_success(
    postgres_migrated_engine: Engine,
) -> None:
    """The pre-claim duplicate check finalizes SKIPPED — never a fake SUCCESS."""
    from src.orchestration.pipeline.summarizer import run_daily_summary_generation

    factory = _session_factory(postgres_migrated_engine)
    db = factory()
    try:
        target = date(2026, 9, 2)
        winner_task_run = _seed_task_run(db)
        winner = _seed_running_attempt(db, task_run_id=int(winner_task_run.id), target=target)
        duplicate_task_run = _seed_task_run(db)

        response = run_daily_summary_generation(
            db=db,
            target_date=target,
            queue_task_id=None,
            container=None,
            task_run=duplicate_task_run,
        )
        db.commit()

        assert response == {
            "skipped": True,
            "reason": "already_running",
            "summary_date": "2026-09-02",
        }

        db.refresh(duplicate_task_run)
        assert duplicate_task_run.status == "skipped"
        detail = duplicate_task_run.detail_json or {}
        assert detail["skipped_duplicate"] is True
        assert detail["reason"] == "already_running"

        db.refresh(winner)
        assert winner.status == DailySummaryAttemptStatus.RUNNING.value
    finally:
        db.close()
