"""Real-PostgreSQL coverage for inline pipeline transition traces."""

from datetime import datetime, timezone

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from src.core.pipeline_constants import SessionAnalysisStatus, TaskStatus, TaskType
from src.models.task_run import TaskRun
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.services.pipeline_state import transition_session

pytestmark = pytest.mark.postgres


def test_transition_session_commits_inline_trace_on_real_postgres(
    postgres_migrated_engine: Engine,
) -> None:
    # Given a persisted session and its driving TaskRun.
    with Session(postgres_migrated_engine) as db:
        source = VideoSource(
            source_name="inline-transition-pg",
            camera_name="inline-transition-pg",
            location_name="test",
            source_type="local_directory",
            config_json={"root_path": "/tmp"},
            enabled=True,
        )
        db.add(source)
        db.flush()
        video_session = VideoSession(
            source_id=source.id,
            session_start_time=datetime(2026, 11, 27, tzinfo=timezone.utc),
            session_end_time=datetime(2026, 11, 27, 0, 5, tzinfo=timezone.utc),
            total_duration_seconds=300,
            analysis_status=SessionAnalysisStatus.OPEN,
        )
        task_run = TaskRun(task_type=TaskType.SESSION_ANALYSIS, status=TaskStatus.PENDING)
        db.add_all((video_session, task_run))
        db.flush()

        # When the CAS and inline trace are committed together.
        result = transition_session(
            db,
            video_session.id,
            SessionAnalysisStatus.OPEN,
            SessionAnalysisStatus.SEALED,
            reason="full_scan_completed",
            source="seal_all_open",
            task_run=task_run,
        )
        db.commit()
        video_session_id = video_session.id
        task_run_id = task_run.id

    # Then a separate database session observes both sides of the atomic write.
    with Session(postgres_migrated_engine) as verify:
        persisted_session = verify.get(VideoSession, video_session_id)
        persisted_task_run = verify.get(TaskRun, task_run_id)
        assert result.applied is True
        assert persisted_session is not None
        assert persisted_session.analysis_status == SessionAnalysisStatus.SEALED
        assert persisted_task_run is not None
        assert persisted_task_run.detail_json["transition"] == {
            "from": "open",
            "to": "sealed",
            "reason": "full_scan_completed",
            "source": "seal_all_open",
        }
