from unittest.mock import MagicMock

from sqlalchemy.orm import Session

from src.domain.enums import (
    TaskStatus,
    TaskType,
)
from src.models.task_run import TaskRun
from src.orchestration.tasks.use_case_retry import retry_task


def _mock_dispatcher() -> MagicMock:
    dispatcher = MagicMock()
    dispatcher.dispatch_session_build.return_value = "build-task-1"
    dispatcher.dispatch_analyze_session.return_value = "analysis-task-1"
    dispatcher.dispatch_generate_daily_summary.return_value = "summary-task-1"
    return dispatcher


def test_retry_daily_summary(pg_db: Session) -> None:
    log = TaskRun(
        task_type=TaskType.DAILY_SUMMARY_GENERATION,
        task_target_id=None,
        status=TaskStatus.FAILED,
        detail_json={"target_date": "2026-03-10"},
    )
    pg_db.add(log)
    pg_db.commit()

    dispatcher = _mock_dispatcher()
    result = retry_task(pg_db, log, dispatcher)

    assert result.success is True
    assert result.task_id == "summary-task-1"
    dispatcher.dispatch_generate_daily_summary.assert_called_once()


def test_retry_unsupported_task_type(pg_db: Session) -> None:
    log = TaskRun(
        task_type="unknown_task_type",
        task_target_id=None,
        status=TaskStatus.FAILED,
    )
    pg_db.add(log)
    pg_db.commit()

    result = retry_task(pg_db, log, _mock_dispatcher())

    assert result.success is False
    assert result.error_code == 4004
    assert "does not support retry" in result.error_message
