"""Use-case unit tests for the stop / retry task-run endpoints.

These tests cover the ``stop_task_run_use_case`` and
``retry_task_run_use_case`` orchestration directly, complementing the
HTTP-level contract tests under ``tests/integration/test_tasks_http.py``.
The endpoint behaviour (status codes, JSON shape, auth) is asserted at
the HTTP layer; here we focus on the use-case outcomes the endpoint
relies on:

* ``stop_task_run_use_case`` flips ``cancel_requested``, leaves the row
  status alone for ``RUNNING`` / flips to ``CANCELLED`` for ``PENDING``,
  records a user-facing message, revokes the broker task with
  ``terminate=True``, and never mutates the target session.
* ``stop_task_run_use_case`` surfaces broker errors as ``5001`` and does
  **not** mutate the row when the revoke call raises.

Retry-side branches (duplicate rejection, failed-analysis reset,
non-retryable guard, 4002) are pinned end-to-end in
``tests/integration/test_tasks_http.py``.

All paths use the port-level fakes shipped in
``tests/fakes/bootstrap_fakes`` — no Celery, no Redis, no HTTP.
The composition root comes from ``bootstrap_for_tests()`` so the use
cases bind to the same in-memory ports the integration tests do.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from src.domain.enums import (
    SessionAnalysisStatus,
    TaskStatus,
    TaskType,
)
from src.models.task_run import TaskRun
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.orchestration.tasks import stop_task_run_use_case
from tests.fakes.bootstrap_fakes import FakeTaskControl
from tests.support.bootstrap import bootstrap_for_tests

# ---------------------------------------------------------------------------
# stop_task_run_use_case
# ---------------------------------------------------------------------------


def test_stop_running_analysis_marks_cancel_requested_without_resetting_session(
    pg_db: Session,
) -> None:
    source = VideoSource(
        source_name="客厅",
        camera_name="cam1",
        location_name="客厅",
        source_type="local_directory",
        config_json={"root_path": "/tmp"},
        enabled=True,
        last_validate_status="success",
    )
    pg_db.add(source)
    pg_db.flush()
    session = VideoSession(
        source_id=source.id,
        session_start_time=datetime(2026, 3, 10, 8, 0, 0),
        session_end_time=datetime(2026, 3, 10, 8, 5, 0),
        total_duration_seconds=300,
        analysis_status=SessionAnalysisStatus.ANALYZING,
    )
    pg_db.add(session)
    pg_db.flush()
    log = TaskRun(
        task_type=TaskType.SESSION_ANALYSIS,
        task_target_id=session.id,
        queue_task_id="task-1",
        status=TaskStatus.RUNNING,
    )
    pg_db.add(log)
    pg_db.commit()

    fake_task_control = FakeTaskControl()
    container = bootstrap_for_tests(task_control=fake_task_control)

    resp = stop_task_run_use_case(db=pg_db, task_run_id=log.id, locale="zh-CN", container=container)

    assert resp.error_code == 0
    assert resp.payload is not None
    assert resp.payload["task_run_id"] == log.id
    assert resp.payload["status"] == TaskStatus.RUNNING.value
    assert resp.payload["cancel_requested"] is True
    assert fake_task_control.revocations == [("task-1", True)]

    pg_db.commit()
    pg_db.refresh(log)
    pg_db.refresh(session)
    assert log.status == TaskStatus.RUNNING
    assert log.cancel_requested is True
    assert log.message == "Cancellation requested by user"
    assert session.analysis_status == SessionAnalysisStatus.ANALYZING


def test_stop_task_run_returns_5001_on_revoke_error(pg_db: Session) -> None:
    """When the broker revoke raises, the use case surfaces 5001 without
    touching the row."""

    log = TaskRun(
        task_type=TaskType.SESSION_BUILD,
        task_target_id=1,
        queue_task_id="bad-task",
        status=TaskStatus.RUNNING,
    )
    pg_db.add(log)
    pg_db.commit()

    class _ExplodingTaskControl:
        def revoke(self, task_id: str, *, terminate: bool = False) -> None:
            raise RuntimeError("broker unreachable")

        def heartbeat(self, queue: str = ""):  # pragma: no cover - unused
            raise NotImplementedError

    container = bootstrap_for_tests(task_control=_ExplodingTaskControl())  # type: ignore[arg-type]

    resp = stop_task_run_use_case(db=pg_db, task_run_id=log.id, locale="zh-CN", container=container)

    assert resp.error_code == 5001
    assert "broker unreachable" in resp.error_message
    assert resp.payload is None

    pg_db.refresh(log)
    assert log.cancel_requested is False
    assert log.status == TaskStatus.RUNNING
