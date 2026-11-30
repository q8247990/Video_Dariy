from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from sqlalchemy import func
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from src.contracts.commands import SessionBuildCommand
from src.domain.enums import TaskStatus, TaskType
from src.infrastructure.tasks.celery_dispatcher import CeleryTaskDispatcher
from src.models.task_run import TaskRun
from src.services.dispatch import (
    bind_or_create_running_task_run,
    create_pending_task_run,
    record_deferred_hot_scan,
)

pytestmark = pytest.mark.postgres


def _claim_source_scan(engine: Engine, scan_mode: str) -> tuple[int, bool]:
    local_session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with local_session() as db:
        task_run, created = create_pending_task_run(
            db,
            task_type=TaskType.SESSION_BUILD,
            task_target_id=101,
            detail_json={"scan_mode": scan_mode, "source_id": 101},
        )
        db.commit()
        return task_run.id, created


def test_concurrent_source_scan_claims_create_one_active_build(
    postgres_migrated_engine: Engine,
) -> None:
    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(
            executor.map(
                lambda mode: _claim_source_scan(postgres_migrated_engine, mode),
                ["hot", "hot"],
            )
        )

    with Session(postgres_migrated_engine) as db:
        active_count = (
            db.query(func.count(TaskRun.id))
            .filter(
                TaskRun.task_type == TaskType.SESSION_BUILD,
                TaskRun.task_target_id == 101,
                TaskRun.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
            )
            .scalar()
        )

    assert sum(created for _, created in claims) == 1
    assert active_count == 1


def test_hot_collision_records_recoverable_deferred_task_run(
    postgres_migrated_engine: Engine,
) -> None:
    with Session(postgres_migrated_engine) as db:
        full_log, created = create_pending_task_run(
            db,
            task_type=TaskType.SESSION_BUILD,
            task_target_id=202,
            detail_json={"scan_mode": "full", "source_id": 202},
        )
        assert created is True
        duplicate, duplicate_created = create_pending_task_run(
            db,
            task_type=TaskType.SESSION_BUILD,
            task_target_id=202,
            detail_json={"scan_mode": "hot", "source_id": 202},
        )
        assert duplicate_created is False
        deferred = record_deferred_hot_scan(db, 202, duplicate)
        db.commit()

        assert deferred.status == TaskStatus.SKIPPED
        assert deferred.detail_json["reason"] == "full_scan_in_progress"
        assert deferred.detail_json["active_task_run_id"] == full_log.id


def test_full_dispatch_supersedes_hot_and_enqueues_full_on_postgres(
    postgres_migrated_engine: Engine,
) -> None:
    local_session = sessionmaker(bind=postgres_migrated_engine, autocommit=False, autoflush=False)
    with local_session() as db:
        hot_log, created = create_pending_task_run(
            db,
            task_type=TaskType.SESSION_BUILD,
            task_target_id=303,
            detail_json={"scan_mode": "hot", "source_id": 303},
        )
        assert created is True
        db.commit()
        hot_log_id = hot_log.id

        task_id = CeleryTaskDispatcher().dispatch_session_build(
            db,
            SessionBuildCommand(source_id=303, scan_mode="full"),
        )
        db.commit()

        hot_log = db.query(TaskRun).filter(TaskRun.id == hot_log_id).one()
        full_log = (
            db.query(TaskRun)
            .filter(
                TaskRun.task_type == TaskType.SESSION_BUILD,
                TaskRun.task_target_id == 303,
                TaskRun.status == TaskStatus.PENDING,
            )
            .one()
        )
        assert task_id == full_log.queue_task_id
        assert hot_log.status == TaskStatus.CANCELLED
        assert full_log.detail_json["scan_mode"] == "full"


def test_stale_queue_message_for_timed_out_row_binds_to_none_on_postgres(
    postgres_migrated_engine: Engine,
) -> None:
    local_session = sessionmaker(bind=postgres_migrated_engine, autocommit=False, autoflush=False)
    with local_session() as db:
        stale_log, created = create_pending_task_run(
            db,
            task_type=TaskType.SESSION_BUILD,
            task_target_id=404,
            detail_json={"scan_mode": "hot", "source_id": 404},
        )
        assert created is True
        stale_log.queue_task_id = "queue-old"
        db.commit()
        stale_log_id = stale_log.id

    with local_session() as db:
        stale_row = db.query(TaskRun).filter(TaskRun.id == stale_log_id).one()
        stale_row.status = TaskStatus.TIMEOUT
        stale_row.finished_at = datetime.now(timezone.utc)
        stale_row.message = "Pending task was never picked up by a worker; timed out"
        db.commit()

    with local_session() as db:
        bound = bind_or_create_running_task_run(
            db,
            queue_task_id="queue-old",
            task_type=TaskType.SESSION_BUILD,
            task_target_id=404,
            detail_json={"scan_mode": "hot", "source_id": 404},
        )
        db.commit()

        assert bound is None
        stale_row = db.query(TaskRun).filter(TaskRun.id == stale_log_id).one()
        assert stale_row.status == TaskStatus.TIMEOUT
        assert (
            db.query(TaskRun)
            .filter(TaskRun.task_target_id == 404, TaskRun.id != stale_log_id)
            .count()
            == 0
        )


def test_stale_message_insert_collision_returns_none_on_postgres(
    postgres_migrated_engine: Engine,
) -> None:
    local_session = sessionmaker(bind=postgres_migrated_engine, autocommit=False, autoflush=False)
    with local_session() as db:
        active_log, created = create_pending_task_run(
            db,
            task_type=TaskType.SESSION_BUILD,
            task_target_id=505,
            detail_json={"scan_mode": "hot", "source_id": 505},
        )
        assert created is True
        active_log.queue_task_id = "queue-active"
        db.commit()
        active_log_id = active_log.id

    with local_session() as db:
        active_row = db.query(TaskRun).filter(TaskRun.id == active_log_id).one()
        active_row.status = TaskStatus.RUNNING
        active_row.started_at = datetime.now(timezone.utc)
        db.commit()

    with local_session() as db:
        bound = bind_or_create_running_task_run(
            db,
            queue_task_id="queue-stale",
            task_type=TaskType.SESSION_BUILD,
            task_target_id=505,
            detail_json={"scan_mode": "hot", "source_id": 505},
        )
        db.commit()

        assert bound is None
        assert db.query(TaskRun).filter(TaskRun.queue_task_id == "queue-stale").count() == 0
