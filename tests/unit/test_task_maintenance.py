"""Test task maintenance heartbeat.

These tests are simplified since the old reconcile_pipeline_tasks has been
replaced by the heartbeat task with different responsibilities.
"""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, update
from sqlalchemy.orm import Session

from src.core.pipeline_constants import SessionAnalysisStatus, TaskStatus, TaskType
from src.models.pipeline_transition_log import PipelineTransitionLog
from src.models.session_analysis_checkpoint import SessionAnalysisCheckpoint
from src.models.task_log import TaskLog
from src.models.video_file import VideoFile
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.orchestration.bootstrap import bootstrap_for_tests
from src.orchestration.bootstrap_fakes import FakeTaskDispatcher
from src.services.maintenance import (
    mark_missing_video_files,
    recover_orphan_pending_tasks,
    recover_timed_out_tasks,
)

SessionFactory = Callable[[], Session]


def _bind_fake_dispatcher(monkeypatch: pytest.MonkeyPatch) -> FakeTaskDispatcher:
    dispatcher = FakeTaskDispatcher()
    container = bootstrap_for_tests(dispatcher=dispatcher)
    monkeypatch.setattr("src.orchestration.container_holder._container", container)
    return dispatcher


def test_worker_loss_after_checkpoint_auto_resumes_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    pg_db_factory: SessionFactory,
) -> None:
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        source = VideoSource(
            source_name="cam",
            camera_name="cam",
            location_name="home",
            source_type="local_directory",
            last_validate_status="success",
            enabled=True,
        )
        db.add(source)
        db.flush()
        session = VideoSession(
            source_id=source.id,
            session_start_time=datetime(2026, 3, 10, 8, 0, 0, tzinfo=timezone.utc),
            session_end_time=datetime(2026, 3, 10, 8, 5, 0, tzinfo=timezone.utc),
            total_duration_seconds=300,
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
        db.add(task_log)
        db.add(
            SessionAnalysisCheckpoint(
                session_id=session.id,
                analysis_run_id="run",
                chunk_index=0,
                sub_chunk_index=0,
                start_offset_seconds=0,
                input_fingerprint="a" * 64,
                state="success",
                completed_at=datetime.now(timezone.utc) - timedelta(hours=2),
            )
        )
        db.commit()
        dispatcher = _bind_fake_dispatcher(monkeypatch)
        monkeypatch.setattr("src.core.celery_app.celery_app.control.revoke", MagicMock())

        now = datetime.now(timezone.utc)
        count = recover_timed_out_tasks(db, now, dispatcher=dispatcher)
        db.commit()

        assert count == 1
        db.refresh(task_log)
        db.refresh(session)
        assert task_log.status == TaskStatus.TIMEOUT
        assert session.analysis_status == SessionAnalysisStatus.SEALED
        assert len(dispatcher.dispatched_analyze_session) == 1

        assert recover_timed_out_tasks(db, now, dispatcher=dispatcher) == 0
        assert len(dispatcher.dispatched_analyze_session) == 1
    finally:
        db.close()


def test_healthy_queued_pending_task_is_not_falsely_timed_out(
    pg_db_factory: SessionFactory,
) -> None:
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        pending = TaskLog(
            task_type=TaskType.SESSION_BUILD,
            task_target_id=1,
            status=TaskStatus.PENDING,
            detail_json={"scan_mode": "hot"},
        )
        pending.created_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.add(pending)
        db.commit()

        now = datetime.now(timezone.utc)
        count = recover_orphan_pending_tasks(db, now, dispatcher=FakeTaskDispatcher())
        db.commit()

        assert count == 0
        db.refresh(pending)
        assert pending.status == TaskStatus.PENDING
    finally:
        db.close()


def test_unleased_stale_build_task_times_out_and_revokes(
    monkeypatch: pytest.MonkeyPatch,
    pg_db_factory: SessionFactory,
) -> None:
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        pending = TaskLog(
            task_type=TaskType.SESSION_BUILD,
            task_target_id=1,
            status=TaskStatus.PENDING,
            detail_json={"scan_mode": "full"},
            queue_task_id="lost-celery-task-id",
        )
        pending.created_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        db.add(pending)
        db.commit()

        revoke_mock = MagicMock()
        monkeypatch.setattr("src.core.celery_app.celery_app.control.revoke", revoke_mock)

        now = datetime.now(timezone.utc)
        dispatcher = FakeTaskDispatcher()
        count = recover_orphan_pending_tasks(db, now, dispatcher=dispatcher)
        db.commit()

        assert count == 1
        db.refresh(pending)
        assert pending.status == TaskStatus.TIMEOUT
        assert pending.message == "Pending task was never picked up by a worker; timed out"
        revoke_mock.assert_called_once_with("lost-celery-task-id", terminate=True)

        assert recover_orphan_pending_tasks(db, now, dispatcher=dispatcher) == 0
    finally:
        db.close()


def test_unleased_analysis_within_vision_grace_is_not_touched(
    pg_db_factory: SessionFactory,
) -> None:
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        pending = TaskLog(
            task_type=TaskType.SESSION_ANALYSIS,
            task_target_id=1,
            status=TaskStatus.PENDING,
            detail_json={"priority": "hot"},
            queue_task_id="queued-celery-task-id",
        )
        pending.created_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        db.add(pending)
        db.commit()

        now = datetime.now(timezone.utc)
        count = recover_orphan_pending_tasks(db, now, dispatcher=FakeTaskDispatcher())
        db.commit()

        assert count == 0
        db.refresh(pending)
        assert pending.status == TaskStatus.PENDING
    finally:
        db.close()


def test_unleased_analysis_past_grace_is_not_requeued(
    pg_db_factory: SessionFactory,
) -> None:
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        source = VideoSource(
            source_name="cam",
            camera_name="cam",
            location_name="home",
            source_type="local_directory",
            last_validate_status="success",
            enabled=True,
        )
        db.add(source)
        db.flush()
        session = VideoSession(
            source_id=source.id,
            session_start_time=datetime.now(timezone.utc) - timedelta(hours=2),
            session_end_time=datetime.now(timezone.utc) - timedelta(hours=2),
            analysis_status=SessionAnalysisStatus.ANALYZING,
        )
        db.add(session)
        db.flush()
        pending = TaskLog(
            task_type=TaskType.SESSION_ANALYSIS,
            task_target_id=session.id,
            status=TaskStatus.PENDING,
            detail_json={"priority": "hot"},
            queue_task_id="lost-analysis-task-id",
        )
        pending.created_at = datetime.now(timezone.utc) - timedelta(hours=2)
        db.add(pending)
        db.commit()

        now = datetime.now(timezone.utc)
        dispatcher = FakeTaskDispatcher()
        count = recover_orphan_pending_tasks(db, now, dispatcher=dispatcher)
        db.commit()

        # C-plan: a queued analyzer row may still sit in the broker queue, so
        # wall-clock age alone must never time it out nor re-dispatch it.
        assert count == 0
        assert dispatcher.dispatched_analyze_session == []
        db.refresh(pending)
        assert pending.status == TaskStatus.PENDING
        assert pending.recovery_attempt == 0
        assert pending.finished_at is None
        assert recover_orphan_pending_tasks(db, now, dispatcher=dispatcher) == 0
    finally:
        db.close()


def test_cancelled_analysis_is_not_auto_resumed(
    monkeypatch: pytest.MonkeyPatch,
    pg_db_factory: SessionFactory,
) -> None:
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        source = VideoSource(
            source_name="cam",
            camera_name="cam",
            location_name="home",
            source_type="local_directory",
            last_validate_status="success",
            enabled=True,
        )
        db.add(source)
        db.flush()
        session = VideoSession(
            source_id=source.id,
            session_start_time=datetime.now(timezone.utc),
            session_end_time=datetime.now(timezone.utc),
            analysis_status=SessionAnalysisStatus.ANALYZING,
        )
        db.add(session)
        db.flush()
        task_log = TaskLog(
            task_type=TaskType.SESSION_ANALYSIS,
            task_target_id=session.id,
            status=TaskStatus.RUNNING,
            cancel_requested=True,
            recovery_attempt=0,
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
            lease_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        db.add(task_log)
        db.commit()
        dispatcher = _bind_fake_dispatcher(monkeypatch)

        now = datetime.now(timezone.utc)
        # Issue 5 contract update: a cancel-requested row whose lease has
        # expired is no longer silently skipped — it is finalized as
        # CANCELLED (count 1). The invariant this test actually guards
        # still holds: a cancelled analysis run is NEVER auto-resumed,
        # and the session is rolled back from ANALYZING.
        assert recover_timed_out_tasks(db, now, dispatcher=dispatcher) == 1
        assert len(dispatcher.dispatched_analyze_session) == 0
        db.commit()
        db.refresh(task_log)
        db.refresh(session)
        assert task_log.status == TaskStatus.CANCELLED
        assert session.analysis_status == SessionAnalysisStatus.SEALED
    finally:
        db.close()


def test_exhausted_recovery_budget_records_terminal_reason(
    monkeypatch: pytest.MonkeyPatch,
    pg_db_factory: SessionFactory,
) -> None:
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        source = VideoSource(
            source_name="cam",
            camera_name="cam",
            location_name="home",
            source_type="local_directory",
            last_validate_status="success",
            enabled=True,
        )
        db.add(source)
        db.flush()
        session = VideoSession(
            source_id=source.id,
            session_start_time=datetime.now(timezone.utc),
            session_end_time=datetime.now(timezone.utc),
            analysis_status=SessionAnalysisStatus.ANALYZING,
        )
        db.add(session)
        db.flush()
        task_log = TaskLog(
            task_type=TaskType.SESSION_ANALYSIS,
            task_target_id=session.id,
            status=TaskStatus.RUNNING,
            recovery_attempt=3,
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
            lease_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        db.add(task_log)
        db.commit()
        dispatcher = _bind_fake_dispatcher(monkeypatch)

        assert recover_timed_out_tasks(db, datetime.now(timezone.utc), dispatcher=dispatcher) == 1
        db.commit()

        db.refresh(task_log)
        assert task_log.status == TaskStatus.TIMEOUT
        assert task_log.message == f"Automatic recovery limit reached for session {session.id}"
        assert len(dispatcher.dispatched_analyze_session) == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Recovery transaction boundaries: per-row SAVEPOINT, applied-only counters
# ---------------------------------------------------------------------------


def _seed_stale_analysis_run(
    db: Session,
    now: datetime,
    *,
    queue_task_id: str,
) -> tuple[VideoSession, TaskLog]:
    """One RUNNING analysis row whose lease + timeout window have both expired."""
    source = VideoSource(
        source_name=f"cam-{queue_task_id}",
        camera_name="cam",
        location_name="home",
        source_type="local_directory",
        last_validate_status="success",
        enabled=True,
    )
    db.add(source)
    db.flush()
    session = VideoSession(
        source_id=source.id,
        session_start_time=now - timedelta(hours=3),
        session_end_time=now - timedelta(hours=2),
        analysis_status=SessionAnalysisStatus.ANALYZING,
    )
    db.add(session)
    db.flush()
    task_log = TaskLog(
        task_type=TaskType.SESSION_ANALYSIS,
        task_target_id=session.id,
        status=TaskStatus.RUNNING,
        queue_task_id=queue_task_id,
        started_at=now - timedelta(hours=2),
        last_heartbeat_at=now - timedelta(hours=2),
        lease_expires_at=now - timedelta(hours=1),
    )
    db.add(task_log)
    db.commit()
    return session, task_log


def test_lease_sweep_dispatcher_error_rolls_back_only_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
    pg_db_factory: SessionFactory,
) -> None:
    """A dispatcher failure on one expired row must not discard the other row's recovery.

    Two expired analysis rows share one sweep. The dispatcher raises for the
    first-dispatched row: its SAVEPOINT rolls the row back (stays RUNNING,
    attempt 0, session still ANALYZING) while the other row still terminalizes
    (TIMEOUT, attempt 1, session SEALED, fresh dispatch). The counter reflects
    applied rows only, the sweep does not raise, and a following sweep recovers
    the rolled-back row.
    """
    monkeypatch.setattr("src.core.celery_app.celery_app.control.revoke", MagicMock())
    db: Session = pg_db_factory()
    try:
        now = datetime.now(timezone.utc)
        session_a, log_a = _seed_stale_analysis_run(db, now, queue_task_id="queue-sweep-a")
        session_b, log_b = _seed_stale_analysis_run(db, now, queue_task_id="queue-sweep-b")

        class RaisingDispatcher(FakeTaskDispatcher):
            def __init__(self) -> None:
                super().__init__()
                self.raise_for: int | None = None

            def dispatch_analyze_session(self, db_arg: object, command: object) -> str | None:
                if command.session_id == self.raise_for:  # type: ignore[attr-defined]
                    raise RuntimeError("simulated broker outage")
                return super().dispatch_analyze_session(db_arg, command)

        dispatcher = RaisingDispatcher()
        # Whichever row the sweep visits first gets the failing dispatch; the
        # other row must still fully recover.
        dispatcher.raise_for = log_a.task_target_id

        assert recover_timed_out_tasks(db, now, dispatcher=dispatcher) == 1
        db.commit()

        db.refresh(log_a)
        db.refresh(log_b)
        db.refresh(session_a)
        db.refresh(session_b)
        recovered_logs = [log for log in (log_a, log_b) if log.status == TaskStatus.TIMEOUT]
        rolled_back_logs = [log for log in (log_a, log_b) if log.status == TaskStatus.RUNNING]
        assert len(recovered_logs) == 1
        assert len(rolled_back_logs) == 1
        assert recovered_logs[0].recovery_attempt == 1
        assert rolled_back_logs[0].recovery_attempt == 0
        assert len(dispatcher.dispatched_analyze_session) == 1
        assert (
            dispatcher.dispatched_analyze_session[0].session_id == recovered_logs[0].task_target_id
        )

        # The rolled-back row's session is untouched; the recovered row's session
        # went ANALYZING -> SEALED.
        sealed = [s for s in (session_a, session_b) if s.analysis_status == "sealed"]
        still_analyzing = [s for s in (session_a, session_b) if s.analysis_status == "analyzing"]
        assert len(sealed) == 1 and len(still_analyzing) == 1

        # The next sweep with a healthy dispatcher recovers the remaining row:
        # nothing was lost to a global rollback.
        assert recover_timed_out_tasks(db, now, dispatcher=FakeTaskDispatcher()) == 1
        db.commit()
        db.refresh(log_a)
        db.refresh(log_b)
        assert log_a.status == TaskStatus.TIMEOUT
        assert log_b.status == TaskStatus.TIMEOUT
        assert log_a.recovery_attempt == 1
        assert log_b.recovery_attempt == 1
    finally:
        db.close()


def test_lease_sweep_cas_loss_does_not_abort_sweep(
    monkeypatch: pytest.MonkeyPatch,
    pg_db_factory: SessionFactory,
) -> None:
    """Three expired rows: one recovers, one dispatcher-fails, one loses its CAS.

    Row C's status is terminalized externally just before its CAS runs (with
    ``synchronize_session=False`` so the sweep loses at the SQL level, exactly
    like a concurrent beat). Row B's dispatcher raises. The sweep must not
    raise, must count only row A, and row A's audit must survive — proof the
    per-row SAVEPOINTs replaced the old sweep-poisoning rollback.
    """
    db: Session = pg_db_factory()
    try:
        now = datetime.now(timezone.utc)
        _session_a, log_a = _seed_stale_analysis_run(db, now, queue_task_id="queue-race-a")
        _session_b, log_b = _seed_stale_analysis_run(db, now, queue_task_id="queue-race-b")
        _session_c, log_c = _seed_stale_analysis_run(db, now, queue_task_id="queue-race-c")
        ids = {name: row.id for name, row in (("a", log_a), ("b", log_b), ("c", log_c))}

        def racing_revoke(task_id: str, **kwargs: object) -> None:
            if kwargs.get("terminate") and task_id == "queue-race-c":
                db.execute(
                    update(TaskLog)
                    .where(TaskLog.id == ids["c"])
                    .values(status=TaskStatus.SUCCESS, finished_at=now),
                    execution_options={"synchronize_session": False},
                )

        monkeypatch.setattr("src.core.celery_app.celery_app.control.revoke", racing_revoke)

        class RaisingDispatcher(FakeTaskDispatcher):
            def dispatch_analyze_session(self, db_arg: object, command: object) -> str | None:
                if command.session_id == log_b.task_target_id:  # type: ignore[attr-defined]
                    raise RuntimeError("simulated broker outage")
                return super().dispatch_analyze_session(db_arg, command)

        dispatcher = RaisingDispatcher()
        assert recover_timed_out_tasks(db, now, dispatcher=dispatcher) == 1
        db.commit()

        db.refresh(log_a)
        db.refresh(log_b)
        db.refresh(log_c)
        assert log_a.status == TaskStatus.TIMEOUT
        assert log_a.recovery_attempt == 1
        assert log_b.status == TaskStatus.RUNNING
        assert log_b.recovery_attempt == 0
        assert log_c.status == TaskStatus.SUCCESS  # external terminalization survived
        assert log_c.recovery_attempt == 0
        assert len(dispatcher.dispatched_analyze_session) == 1

        transition_counts = dict(
            db.query(PipelineTransitionLog.aggregate_id, func.count(PipelineTransitionLog.id))
            .filter(
                PipelineTransitionLog.aggregate_type == "TaskLog",
                PipelineTransitionLog.aggregate_id.in_(list(ids.values())),
            )
            .group_by(PipelineTransitionLog.aggregate_id)
            .all()
        )
        # Row A's terminal flip is fully audited; the failed / lost rows wrote
        # nothing — the signature of savepoint-scoped recovery.
        assert transition_counts.get(ids["a"], 0) == 1
        assert ids["b"] not in transition_counts
        assert ids["c"] not in transition_counts
    finally:
        db.close()


def _make_source_with_files(db: Session, tmp_path, paused: bool = False):
    source = VideoSource(
        source_name="cam",
        camera_name="living",
        location_name="home",
        source_type="local_directory",
        last_validate_status="success",
        enabled=True,
        source_paused=paused,
    )
    db.add(source)
    db.flush()
    (tmp_path / "2026010100").mkdir()
    present = tmp_path / "2026010100" / "present.mp4"
    present.write_bytes(b"video")
    present_file = VideoFile(
        source_id=source.id,
        file_name="present.mp4",
        file_path=str(present),
        start_time=datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc),
    )
    missing_file = VideoFile(
        source_id=source.id,
        file_name="gone.mp4",
        file_path=str(tmp_path / "2026010100" / "gone.mp4"),
        start_time=datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 1, 1, 0, 2, 0, tzinfo=timezone.utc),
    )
    db.add_all([present_file, missing_file])
    db.commit()
    return source, present_file, missing_file


def testmark_missing_video_files_sweeps_enabled_local_sources(
    tmp_path, monkeypatch: pytest.MonkeyPatch, pg_db_factory: SessionFactory
) -> None:
    monkeypatch.setattr("src.core.config.settings.VIDEO_ROOT_PATH", str(tmp_path))
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        _, present_file, missing_file = _make_source_with_files(db, tmp_path)

        marked = mark_missing_video_files(db)
        db.commit()
        db.refresh(present_file)
        db.refresh(missing_file)

        assert marked == 1
        assert present_file.file_missing is False
        assert missing_file.file_missing is True
    finally:
        db.close()


def testmark_missing_video_files_skips_paused_sources(
    tmp_path, monkeypatch: pytest.MonkeyPatch, pg_db_factory: SessionFactory
) -> None:
    monkeypatch.setattr("src.core.config.settings.VIDEO_ROOT_PATH", str(tmp_path))
    session_factory = pg_db_factory
    db: Session = session_factory()
    try:
        _, _, missing_file = _make_source_with_files(db, tmp_path, paused=True)

        marked = mark_missing_video_files(db)
        db.commit()
        db.refresh(missing_file)

        assert marked == 0
        assert missing_file.file_missing is False
    finally:
        db.close()
