from sqlalchemy.orm import Session

from src.core.pipeline_constants import SessionAnalysisStatus, TaskStatus, TaskType
from src.models.task_run import TaskRun
from src.models.video_session import VideoSession


def find_running_source_task_type(db: Session, source_id: int) -> str | None:
    running_source_task = (
        db.query(TaskRun.task_type)
        .filter(
            TaskRun.task_target_id == source_id,
            TaskRun.status == TaskStatus.RUNNING,
            TaskRun.task_type == TaskType.SESSION_BUILD,
        )
        .order_by(TaskRun.created_at.desc())
        .first()
    )
    if running_source_task is not None:
        return str(running_source_task[0])

    running_analyzing_session = (
        db.query(VideoSession.id)
        .filter(
            VideoSession.source_id == source_id,
            VideoSession.analysis_status == SessionAnalysisStatus.ANALYZING,
        )
        .first()
    )
    if running_analyzing_session is not None:
        return TaskType.SESSION_ANALYSIS

    return None
