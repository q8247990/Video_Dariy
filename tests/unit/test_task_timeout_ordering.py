"""Celery time-limit vs recovery-timeout ordering.

The running-lease recovery terminalizes RUNNING rows whose timeout window
elapsed; if that window sits at or below the task's SOFT limit, a live
worker is terminalized (and re-dispatched) while it is still working.
These tests read the limits off the live Celery registry and the
maintenance constants module — no duplicated numbers — and pin the
strict ``soft < recovery_timeout < hard`` ordering per task type, the
lease floor, and the soft-limit exception finalize path.
"""

from __future__ import annotations

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.orm import Session

import src.tasks.session_build
import src.tasks.summarizer
from src.core.celery_app import celery_app
from src.core.config import settings
from src.domain.enums import TaskStatus, TaskType
from src.models.task_run import TaskRun
from src.models.video_source import VideoSource
from src.orchestration.pipeline import session_build as _pipeline_session_build
from src.services.maintenance.constants import (
    ANALYSIS_BASE_TIMEOUT_SECONDS,
    DAILY_SUMMARY_TIMEOUT_SECONDS,
    FULL_BUILD_TIMEOUT_SECONDS,
    HOT_BUILD_TIMEOUT_SECONDS,
)

# Imported purely for their @celery_app.task registration side-effects.
_REGISTERED_TASK_MODULES = (src.tasks.session_build, src.tasks.summarizer)

_HOT_BUILD = "src.tasks.session_build.hot_build_task"
_FULL_BUILD = "src.tasks.session_build.full_build_task"
_DAILY_SUMMARY = "src.tasks.summarizer.generate_daily_summary_task"


def _effective_limits(task_name: str) -> tuple[int, int]:
    """(soft, hard) limits as the worker sees them, resolving global fallbacks."""
    task = celery_app.tasks[task_name]
    soft = task.soft_time_limit
    hard = task.time_limit
    if soft is None:
        soft = celery_app.conf.task_soft_time_limit
    if hard is None:
        hard = celery_app.conf.task_time_limit
    assert soft is not None and hard is not None, task_name
    return int(soft), int(hard)


@pytest.mark.parametrize(
    ("task_name", "recovery_timeout_seconds"),
    [
        pytest.param(_HOT_BUILD, HOT_BUILD_TIMEOUT_SECONDS, id="hot_build"),
        pytest.param(_FULL_BUILD, FULL_BUILD_TIMEOUT_SECONDS, id="full_build"),
        pytest.param(_DAILY_SUMMARY, DAILY_SUMMARY_TIMEOUT_SECONDS, id="daily_summary"),
    ],
)
def test_recovery_timeout_strictly_between_soft_and_hard_limits(
    task_name: str, recovery_timeout_seconds: int
) -> None:
    """The heartbeat only terminalizes after the worker's own soft budget failed."""
    soft_limit, hard_limit = _effective_limits(task_name)
    assert soft_limit < recovery_timeout_seconds < hard_limit


def test_full_build_carries_its_own_soft_limit() -> None:
    """Without a per-task soft limit the global 3300s would kill a legitimate 3-day FULL."""
    assert celery_app.tasks[_FULL_BUILD].soft_time_limit == 258000


def test_analysis_base_timeout_exceeds_lease_window() -> None:
    """A freshly leased analysis is never timed out inside its own lease."""
    assert settings.ANALYSIS_LEASE_SECONDS < ANALYSIS_BASE_TIMEOUT_SECONDS


def test_soft_time_limit_error_finalizes_build_task_run_as_failed(
    pg_db_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SoftTimeLimitExceeded rides the build wrapper's ``except Exception`` to FAILED.

    The recovery timeout ordering (above) assumes the worker-side handler
    terminalizes the TaskRun; if the envelope ever let the exception escape
    before the finalize, the row would sit RUNNING until the heartbeat —
    this pins that it does not.
    """
    db: Session = pg_db_factory()
    try:

        def _raise_soft_limit(*args: object, **kwargs: object) -> None:
            raise SoftTimeLimitExceeded()

        monkeypatch.setattr(_pipeline_session_build, "run_hot", _raise_soft_limit)
        source = VideoSource(
            source_name="soft-limit-cam",
            camera_name="soft-limit-cam",
            location_name="home",
            source_type="local_directory",
            last_validate_status="success",
            config_json={"root_path": "/tmp/videos"},
            enabled=True,
        )
        db.add(source)
        db.commit()
        source_id = int(source.id)

        with pytest.raises(SoftTimeLimitExceeded):
            _pipeline_session_build.run_hot_build(db, source_id=source_id, queue_task_id="")

        build_log = (
            db.query(TaskRun)
            .filter(
                TaskRun.task_type == TaskType.SESSION_BUILD,
                TaskRun.task_target_id == source_id,
            )
            .one()
        )
        assert build_log.status == TaskStatus.FAILED
        assert build_log.finished_at is not None
    finally:
        db.close()
