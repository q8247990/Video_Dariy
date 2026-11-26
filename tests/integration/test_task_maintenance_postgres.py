from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from src.core.pipeline_constants import SessionAnalysisStatus, TaskStatus, TaskType
from src.models.daily_summary_attempt import DailySummaryGenerationAttempt
from src.models.session_analysis_checkpoint import SessionAnalysisCheckpoint
from src.models.task_log import TaskLog
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.orchestration.bootstrap_fakes import FakeTaskDispatcher
from src.orchestration.summary_attempt.repository import DailySummaryAttemptRepository
from src.services.maintenance import recover_timed_out_tasks
from src.tasks._task_maintenance_orchestration import make_daily_summary_terminal_callback

pytestmark = pytest.mark.postgres


def _seed_stale_daily_summary_run(
    db: Session,
    now: datetime,
    *,
    cancel_requested: bool = False,
) -> tuple[TaskLog, DailySummaryGenerationAttempt]:
    """One RUNNING daily-summary TaskLog + its active attempt, both lease-expired."""
    task_log = TaskLog(
        task_type=TaskType.DAILY_SUMMARY_GENERATION,
        task_target_id=None,
        status=TaskStatus.RUNNING,
        started_at=now - timedelta(hours=2),
        last_heartbeat_at=now - timedelta(hours=2),
        lease_expires_at=now - timedelta(hours=1),
        cancel_requested=cancel_requested,
        detail_json={"target_date": "2026-11-24"},
    )
    db.add(task_log)
    db.flush()
    attempt = DailySummaryGenerationAttempt(
        summary_date=datetime(2026, 11, 24).date(),
        attempt_no=1,
        status="running",
        task_log_id=task_log.id,
        triggered_by="schedule",
        started_at=now - timedelta(hours=2),
        claimed_at=now - timedelta(hours=2),
    )
    db.add(attempt)
    db.commit()
    return task_log, attempt


def test_daily_summary_lease_timeout_terminalizes_correlated_attempt(
    postgres_migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sweep TIMEOUT on a daily-summary row drives its attempt to timed_out too."""
    monkeypatch.setattr(
        "src.core.celery_app.celery_app.control.revoke", lambda *args, **kwargs: None
    )
    now = datetime.now(timezone.utc)
    with Session(postgres_migrated_engine) as db:
        task_log, attempt = _seed_stale_daily_summary_run(db, now)
        task_log_id, attempt_id = int(task_log.id), int(attempt.id)

    with Session(postgres_migrated_engine) as db:
        recovered = recover_timed_out_tasks(
            db,
            now,
            dispatcher=FakeTaskDispatcher(),
            on_daily_summary_terminal=make_daily_summary_terminal_callback(db),
        )
        db.commit()
        assert recovered == 1

    with Session(postgres_migrated_engine) as db:
        refreshed_log = db.query(TaskLog).filter(TaskLog.id == task_log_id).one()
        refreshed_attempt = (
            db.query(DailySummaryGenerationAttempt)
            .filter(DailySummaryGenerationAttempt.id == attempt_id)
            .one()
        )
        assert refreshed_log.status == TaskStatus.TIMEOUT
        assert refreshed_attempt.status == "timed_out"
        assert refreshed_attempt.failure_reason == "timeout"


def test_daily_summary_cancelled_lease_terminalizes_correlated_attempt(
    postgres_migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lease-expired cancel_requested daily-summary row: TaskLog + attempt CANCELLED."""
    monkeypatch.setattr(
        "src.core.celery_app.celery_app.control.revoke", lambda *args, **kwargs: None
    )
    now = datetime.now(timezone.utc)
    with Session(postgres_migrated_engine) as db:
        task_log, attempt = _seed_stale_daily_summary_run(db, now, cancel_requested=True)
        task_log_id, attempt_id = int(task_log.id), int(attempt.id)

    with Session(postgres_migrated_engine) as db:
        recovered = recover_timed_out_tasks(
            db,
            now,
            dispatcher=FakeTaskDispatcher(),
            on_daily_summary_terminal=make_daily_summary_terminal_callback(db),
        )
        db.commit()
        assert recovered == 1

    with Session(postgres_migrated_engine) as db:
        refreshed_log = db.query(TaskLog).filter(TaskLog.id == task_log_id).one()
        refreshed_attempt = (
            db.query(DailySummaryGenerationAttempt)
            .filter(DailySummaryGenerationAttempt.id == attempt_id)
            .one()
        )
        assert refreshed_log.status == TaskStatus.CANCELLED
        assert refreshed_attempt.status == "cancelled"
        assert refreshed_attempt.failure_reason == "cancelled"


def test_terminalized_daily_summary_date_can_be_claimed_again(
    postgres_migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the watchdog terminalizes, the partial unique index lets a manual claim win."""
    monkeypatch.setattr(
        "src.core.celery_app.celery_app.control.revoke", lambda *args, **kwargs: None
    )
    now = datetime.now(timezone.utc)
    with Session(postgres_migrated_engine) as db:
        _seed_stale_daily_summary_run(db, now)

    with Session(postgres_migrated_engine) as db:
        recover_timed_out_tasks(
            db,
            now,
            dispatcher=FakeTaskDispatcher(),
            on_daily_summary_terminal=make_daily_summary_terminal_callback(db),
        )
        db.commit()

    with Session(postgres_migrated_engine) as db:
        repo = DailySummaryAttemptRepository(db)
        claim_log = TaskLog(
            task_type=TaskType.DAILY_SUMMARY_GENERATION,
            status=TaskStatus.RUNNING,
            started_at=now,
            lease_expires_at=now + timedelta(minutes=5),
        )
        db.add(claim_log)
        db.flush()
        outcome = repo.claim(
            summary_date=datetime(2026, 11, 24).date(),
            attempt_no=repo.next_attempt_no(datetime(2026, 11, 24).date()),
            triggered_by="manual",
            task_log_id=int(claim_log.id),
        )
        db.commit()
        assert outcome.created is True
        assert outcome.attempt.attempt_no == 2


def test_daily_summary_timeout_without_attempt_terminalizes_row_only(
    postgres_migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that died before its claim commits: callback no-ops, the sweep still applies."""
    monkeypatch.setattr(
        "src.core.celery_app.celery_app.control.revoke", lambda *args, **kwargs: None
    )
    now = datetime.now(timezone.utc)
    with Session(postgres_migrated_engine) as db:
        task_log = TaskLog(
            task_type=TaskType.DAILY_SUMMARY_GENERATION,
            status=TaskStatus.RUNNING,
            started_at=now - timedelta(hours=2),
            last_heartbeat_at=now - timedelta(hours=2),
            lease_expires_at=now - timedelta(hours=1),
        )
        db.add(task_log)
        db.commit()
        task_log_id = int(task_log.id)

    with Session(postgres_migrated_engine) as db:
        recovered = recover_timed_out_tasks(
            db,
            now,
            dispatcher=FakeTaskDispatcher(),
            on_daily_summary_terminal=make_daily_summary_terminal_callback(db),
        )
        db.commit()
        assert recovered == 1

    with Session(postgres_migrated_engine) as db:
        refreshed_log = db.query(TaskLog).filter(TaskLog.id == task_log_id).one()
        assert refreshed_log.status == TaskStatus.TIMEOUT


def test_concurrent_lost_analysis_recovery_creates_one_resume(
    postgres_migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(postgres_migrated_engine) as db:
        source = VideoSource(
            source_name="lease-camera",
            camera_name="lease-camera",
            location_name="test",
            source_type="local_directory",
            last_validate_status="success",
            config_json={"root_path": "/tmp/videos"},
            enabled=True,
        )
        db.add(source)
        db.flush()
        session = VideoSession(
            source_id=source.id,
            session_start_time=datetime.now(timezone.utc) - timedelta(minutes=30),
            session_end_time=datetime.now(timezone.utc) - timedelta(minutes=25),
            analysis_status=SessionAnalysisStatus.ANALYZING,
        )
        db.add(session)
        db.flush()
        task_log = TaskLog(
            task_type=TaskType.SESSION_ANALYSIS,
            task_target_id=session.id,
            status=TaskStatus.RUNNING,
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
            last_heartbeat_at=datetime.now(timezone.utc) - timedelta(hours=2),
            lease_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        checkpoint = SessionAnalysisCheckpoint(
            session_id=session.id,
            analysis_run_id="a" * 64,
            chunk_index=0,
            sub_chunk_index=0,
            start_offset_seconds=0,
            input_fingerprint="b" * 64,
            state="success",
            event_payload={"events": []},
            completed_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )
        db.add_all([task_log, checkpoint])
        db.commit()
        session_id = session.id

    local_session = sessionmaker(bind=postgres_migrated_engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(
        "src.core.celery_app.celery_app.control.revoke", lambda *args, **kwargs: None
    )

    dispatched: list[int] = []

    class RecordingDispatcher(FakeTaskDispatcher):
        def dispatch_analyze_session(self, db: object, command: object) -> str | None:
            dispatched.append(command.session_id)  # type: ignore[attr-defined]
            return super().dispatch_analyze_session(db, command)

    def recover() -> None:
        with local_session() as db:
            recover_timed_out_tasks(
                db, datetime.now(timezone.utc), dispatcher=RecordingDispatcher()
            )
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(recover) for _ in range(2)]
        for future in futures:
            future.result()

    with Session(postgres_migrated_engine) as db:
        assert (
            db.query(func.count(TaskLog.id))
            .filter(
                TaskLog.task_type == TaskType.SESSION_ANALYSIS,
                TaskLog.task_target_id == session_id,
                TaskLog.status == TaskStatus.TIMEOUT,
            )
            .scalar()
            == 1
        )
        assert dispatched == [session_id]
        assert db.query(SessionAnalysisCheckpoint).filter_by(session_id=session_id).count() == 1
