import logging
from typing import Any

from fastapi import APIRouter, Query
from kombu.exceptions import OperationalError

from src.api.common import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, paginate
from src.api.deps import DB, ContainerDep, CurrentUser, Locale, Orchestrator
from src.api.error_status import BusinessCode
from src.contracts.commands import (
    AnalyzeSessionCommand,
    GenerateDailySummaryCommand,
    SessionBuildCommand,
)
from src.core.i18n import t
from src.core.pipeline_constants import (
    ScanMode,
    SessionAnalysisStatus,
    TaskStatus,
    TaskType,
)
from src.models.task_run import TaskRun
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.orchestration.tasks import (
    RetryTaskRunResult,
    StopTaskRunResult,
    retry_task_run_use_case,
    stop_task_run_use_case,
)
from src.schemas.response import BaseResponse, PaginatedResponse
from src.schemas.task_run import TaskRunResponse
from src.services.dispatch import is_singleton_task_running
from src.services.dispatch.outbox import flush_task_deliveries, pending_deliveries
from src.services.pipeline_state import transition_session

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/runs", response_model=PaginatedResponse[TaskRunResponse])
def get_task_runs(
    db: DB,
    current_user: CurrentUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    task_type: str | None = None,
    status: str | None = None,
) -> Any:
    query = db.query(TaskRun)
    if task_type:
        query = query.filter(TaskRun.task_type == task_type)
    if status:
        query = query.filter(TaskRun.status == status)

    query = query.order_by(TaskRun.created_at.desc())
    return paginate(query, page=page, page_size=page_size, schema=TaskRunResponse)


@router.delete("/runs/{id}", response_model=BaseResponse[dict])
def delete_task_run(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    row = db.query(TaskRun).filter(TaskRun.id == id).first()
    if not row:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("task.run_not_found", locale))

    if row.status in {TaskStatus.PENDING, TaskStatus.RUNNING}:
        return BaseResponse(
            code=BusinessCode.UNPROCESSABLE_ENTITY, message=t("task.cannot_delete_active", locale)
        )

    db.delete(row)
    db.commit()
    return BaseResponse(data={})


@router.post("/runs/{id}/stop", response_model=BaseResponse[dict])
def stop_task_run(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    container: ContainerDep,
    id: int,
) -> Any:
    result: StopTaskRunResult = stop_task_run_use_case(
        db=db,
        task_run_id=id,
        locale=locale,
        container=container,
    )
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    db.commit()
    return BaseResponse(data=result.payload)


@router.post("/runs/{id}/retry", response_model=BaseResponse[dict])
def retry_task_run(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    container: ContainerDep,
    id: int,
) -> Any:
    with pending_deliveries() as deliveries:
        result: RetryTaskRunResult = retry_task_run_use_case(
            db=db,
            task_run_id=id,
            locale=locale,
            container=container,
        )
        if result.error_code != 0:
            data = {"task_id": result.task_id} if result.task_id else None
            return BaseResponse(code=result.error_code, message=result.error_message, data=data)
        db.commit()
        flush_task_deliveries(db, deliveries)
    return BaseResponse(data={"task_id": result.task_id})


@router.post("/{id}/build/full", response_model=BaseResponse[dict])
def trigger_full_build(
    db: DB, current_user: CurrentUser, locale: Locale, orchestrator: Orchestrator, id: int
) -> Any:
    """Trigger a full session build for a video source."""
    source = db.query(VideoSource).filter(VideoSource.id == id).first()
    if source is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("source.not_found", locale))
    if not source.enabled:
        return BaseResponse(
            code=BusinessCode.UNPROCESSABLE_ENTITY, message=t("task.source_disabled", locale)
        )

    if is_singleton_task_running(db, TaskType.SESSION_BUILD, id, scan_mode=ScanMode.FULL):
        return BaseResponse(
            code=BusinessCode.UNPROCESSABLE_ENTITY, message=t("task.full_build_running", locale)
        )

    with pending_deliveries() as deliveries:
        try:
            task_id = orchestrator.dispatch_session_build(
                db,
                SessionBuildCommand(source_id=id, scan_mode=ScanMode.FULL),
            )
            db.commit()
            flush_task_deliveries(db, deliveries)
        except OperationalError as e:
            db.rollback()
            logger.exception("Failed to enqueue full build task for source_id=%s", id)
            return BaseResponse(
                code=BusinessCode.UPSTREAM_ERROR,
                message=t("task.queue_unavailable", locale, error=e),
            )
    logger.info(
        "dispatched task task_type=%s target=%s task_id=%s", TaskType.SESSION_BUILD, id, task_id
    )
    return BaseResponse(data={"task_id": task_id})


@router.post("/analyze/{session_id}", response_model=BaseResponse[dict])
def trigger_analyze(
    db: DB, current_user: CurrentUser, locale: Locale, orchestrator: Orchestrator, session_id: int
) -> Any:
    """Trigger AI analysis for a sealed video session."""
    session = db.query(VideoSession).filter(VideoSession.id == session_id).first()
    if session is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("session.not_found", locale))
    if session.analysis_status == SessionAnalysisStatus.ANALYZING:
        return BaseResponse(
            code=BusinessCode.UNPROCESSABLE_ENTITY, message=t("session.is_analyzing", locale)
        )
    if session.analysis_status == SessionAnalysisStatus.OPEN:
        return BaseResponse(
            code=BusinessCode.UNPROCESSABLE_ENTITY, message=t("session.is_open", locale)
        )

    if session.analysis_status in (
        SessionAnalysisStatus.FAILED,
        SessionAnalysisStatus.PARTIAL,
        SessionAnalysisStatus.SUCCESS,
    ):
        transitioned = transition_session(
            db,
            session.id,
            SessionAnalysisStatus(session.analysis_status),
            SessionAnalysisStatus.SEALED,
            reason="manual_reanalysis",
            source="api",
        )
        if not transitioned.applied:
            db.rollback()
            return BaseResponse(
                code=BusinessCode.UNPROCESSABLE_ENTITY, message=t("session.state_changed", locale)
            )
        db.commit()

    priority = session.analysis_priority or "hot"
    with pending_deliveries() as deliveries:
        try:
            task_id = orchestrator.dispatch_analyze_session(
                db,
                AnalyzeSessionCommand(session_id=session_id, priority=priority),
            )
            db.commit()
            flush_task_deliveries(db, deliveries)
        except OperationalError as e:
            db.rollback()
            logger.exception("Failed to enqueue analyze task for session_id=%s", session_id)
            return BaseResponse(
                code=BusinessCode.UPSTREAM_ERROR,
                message=t("task.queue_unavailable", locale, error=e),
            )
    logger.info(
        "dispatched task task_type=%s target=%s task_id=%s",
        TaskType.SESSION_ANALYSIS,
        session_id,
        task_id,
    )
    return BaseResponse(data={"task_id": task_id})


@router.post("/summarize", response_model=BaseResponse[dict])
def trigger_summarize(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    orchestrator: Orchestrator,
    target_date: str | None = None,
) -> Any:
    """Trigger daily summary generation. Date format: YYYY-MM-DD"""
    with pending_deliveries() as deliveries:
        try:
            task_id = orchestrator.dispatch_generate_daily_summary(
                db,
                GenerateDailySummaryCommand(target_date_str=target_date),
            )
            db.commit()
            flush_task_deliveries(db, deliveries)
        except OperationalError as e:
            db.rollback()
            logger.exception("Failed to enqueue summarize task for target_date=%s", target_date)
            return BaseResponse(
                code=BusinessCode.UPSTREAM_ERROR,
                message=t("task.queue_unavailable", locale, error=e),
            )
    logger.info(
        "dispatched task task_type=%s target=%s task_id=%s",
        TaskType.DAILY_SUMMARY_GENERATION,
        target_date,
        task_id,
    )
    return BaseResponse(data={"task_id": task_id})
