"""Golden dispatch parameters at the real dispatcher / persistence boundary."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from src.core.celery_app import celery_app
from src.infrastructure.tasks.celery_dispatcher import CeleryTaskDispatcher
from src.models.task_delivery import TaskDelivery
from src.models.task_log import TaskLog
from src.models.video_source import VideoSource
from src.orchestration.pipeline.commands import (
    AnalyzeSessionCommand,
    GenerateDailySummaryCommand,
    SessionBuildCommand,
)
from src.services.maintenance.hot_scheduling import dispatch_hot_builds


def _delivery_snapshot(db: Session, task_id: str | None) -> dict[str, Any]:
    task_log = db.query(TaskLog).filter(TaskLog.queue_task_id == task_id).one()
    delivery = db.query(TaskDelivery).filter(TaskDelivery.task_log_id == task_log.id).one()
    return {
        "task_type": task_log.task_type,
        "task_target_id": task_log.task_target_id,
        "status": task_log.status,
        "dedupe_key": task_log.dedupe_key,
        "recovery_attempt": task_log.recovery_attempt,
        "detail_json": task_log.detail_json,
        "task_name": delivery.task_name,
        "queue": delivery.queue,
        "args": delivery.args_json,
        "kwargs": delivery.kwargs_json,
    }


def test_scan_hot_and_full_dispatch_snapshots(pg_db: Session) -> None:
    dispatcher = CeleryTaskDispatcher()
    hot_id = dispatcher.dispatch_session_build(
        pg_db, SessionBuildCommand(source_id=7101, scan_mode="hot")
    )
    full_id = dispatcher.dispatch_session_build(
        pg_db, SessionBuildCommand(source_id=7102, scan_mode="full")
    )

    assert [_delivery_snapshot(pg_db, hot_id), _delivery_snapshot(pg_db, full_id)] == [
        {
            "task_type": "session_build",
            "task_target_id": 7101,
            "status": "pending",
            "dedupe_key": "source_scan:7101",
            "recovery_attempt": 0,
            "detail_json": {
                "scan_mode": "hot",
                "source_id": 7101,
                "dedupe_key": "source_scan:7101",
            },
            "task_name": "src.tasks.session_build.hot_build_task",
            "queue": "celery",
            "args": [],
            "kwargs": {"source_id": 7101},
        },
        {
            "task_type": "session_build",
            "task_target_id": 7102,
            "status": "pending",
            "dedupe_key": "source_scan:7102",
            "recovery_attempt": 0,
            "detail_json": {
                "scan_mode": "full",
                "source_id": 7102,
                "dedupe_key": "source_scan:7102",
            },
            "task_name": "src.tasks.session_build.full_build_task",
            "queue": "celery",
            "args": [],
            "kwargs": {"source_id": 7102},
        },
    ]


def test_analysis_hot_and_full_dispatch_snapshots(pg_db: Session) -> None:
    dispatcher = CeleryTaskDispatcher()
    hot_id = dispatcher.dispatch_analyze_session(
        pg_db,
        AnalyzeSessionCommand(session_id=7201, priority="hot", recovery_attempt=0),
    )
    full_id = dispatcher.dispatch_analyze_session(
        pg_db,
        AnalyzeSessionCommand(session_id=7202, priority="full", recovery_attempt=2),
    )

    assert [_delivery_snapshot(pg_db, hot_id), _delivery_snapshot(pg_db, full_id)] == [
        {
            "task_type": "session_analysis",
            "task_target_id": 7201,
            "status": "pending",
            "dedupe_key": "session_analysis|7201",
            "recovery_attempt": 0,
            "detail_json": {
                "priority": "hot",
                "recovery_attempt": 0,
                "dedupe_key": "session_analysis|7201",
            },
            "task_name": "src.tasks.analyzer.analyze_session_task",
            "queue": "analysis_hot",
            "args": [7201],
            "kwargs": {"priority": "hot"},
        },
        {
            "task_type": "session_analysis",
            "task_target_id": 7202,
            "status": "pending",
            "dedupe_key": "session_analysis|7202",
            "recovery_attempt": 2,
            "detail_json": {
                "priority": "full",
                "recovery_attempt": 2,
                "dedupe_key": "session_analysis|7202",
            },
            "task_name": "src.tasks.analyzer.analyze_session_task",
            "queue": "analysis_full",
            "args": [7202],
            "kwargs": {"priority": "full"},
        },
    ]


def test_daily_summary_dated_and_default_dispatch_snapshots(pg_db: Session) -> None:
    dispatcher = CeleryTaskDispatcher()
    dated_id = dispatcher.dispatch_generate_daily_summary(
        pg_db, GenerateDailySummaryCommand(target_date_str="2026-11-25")
    )
    default_id = dispatcher.dispatch_generate_daily_summary(
        pg_db, GenerateDailySummaryCommand(target_date_str=None)
    )

    assert [_delivery_snapshot(pg_db, dated_id), _delivery_snapshot(pg_db, default_id)] == [
        {
            "task_type": "daily_summary_generation",
            "task_target_id": None,
            "status": "pending",
            "dedupe_key": "daily_summary_generation|2026-11-25",
            "recovery_attempt": 0,
            "detail_json": {
                "target_date": "2026-11-25",
                "dedupe_key": "daily_summary_generation|2026-11-25",
            },
            "task_name": "src.tasks.summarizer.generate_daily_summary_task",
            "queue": "celery",
            "args": ["2026-11-25"],
            "kwargs": {},
        },
        {
            "task_type": "daily_summary_generation",
            "task_target_id": None,
            "status": "pending",
            "dedupe_key": "daily_summary_generation|",
            "recovery_attempt": 0,
            "detail_json": {
                "target_date": None,
                "dedupe_key": "daily_summary_generation|",
            },
            "task_name": "src.tasks.summarizer.generate_daily_summary_task",
            "queue": "celery",
            "args": [],
            "kwargs": {},
        },
    ]


def _beat_snapshot(entry_name: str) -> dict[str, Any]:
    entry = celery_app.conf.beat_schedule[entry_name]
    options = entry.get("options", {})
    return {
        "entry_keys": sorted(entry),
        "task": entry["task"],
        "schedule": entry["schedule"],
        "args": list(entry.get("args", ())),
        "kwargs": dict(entry.get("kwargs", {})),
        "queue": options.get("queue", celery_app.conf.task_default_queue),
    }


def test_maintenance_beat_dispatch_snapshots() -> None:
    assert _beat_snapshot("heartbeat") == {
        "entry_keys": ["schedule", "task"],
        "task": "src.tasks.task_maintenance.heartbeat",
        "schedule": 60.0,
        "args": [],
        "kwargs": {},
        "queue": "celery",
    }
    assert _beat_snapshot("dispatch-scheduled-daily-summary") == {
        "entry_keys": ["schedule", "task"],
        "task": "src.tasks.summarizer.dispatch_scheduled_daily_summary_task",
        "schedule": 60.0,
        "args": [],
        "kwargs": {},
        "queue": "celery",
    }


class _MaintenanceDispatcher:
    def __init__(self) -> None:
        self.scan_commands: list[SessionBuildCommand] = []

    def dispatch_session_build(self, _db: Session, command: SessionBuildCommand) -> str:
        self.scan_commands.append(command)
        return "maintenance-hot-task"


def test_maintenance_hot_scheduler_emits_hot_scan_command(pg_db: Session) -> None:
    source = VideoSource(
        source_name="维护调度源",
        camera_name="cam",
        location_name="客厅",
        source_type="local_directory",
        enabled=True,
        source_paused=False,
        last_validate_status="success",
        last_scan_at=None,
    )
    pg_db.add(source)
    pg_db.flush()
    dispatcher = _MaintenanceDispatcher()

    result = dispatch_hot_builds(pg_db, dispatcher=dispatcher)  # type: ignore[arg-type]

    assert result == [{"source_id": source.id, "task_id": "maintenance-hot-task"}]
    assert dispatcher.scan_commands == [
        SessionBuildCommand(source_id=int(source.id), scan_mode="hot")
    ]
