"""Task lifecycle endpoints — thin transport over :mod:`src.orchestration.tasks`.

Every rule (state guards, legal transitions, dedupe / singleton checks,
command construction, commit + at-least-once broker delivery ordering) lives in
the ``src/orchestration/tasks`` use cases. This module only performs dependency
injection and maps use-case results onto ``BaseResponse`` /
``PaginatedResponse`` envelopes.
"""

from typing import Any

from fastapi import APIRouter, Query

from src.api.deps import DB, ContainerDep, CurrentUser, Locale, Orchestrator
from src.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from src.orchestration.tasks import (
    RetryTaskRunResult,
    StopTaskRunResult,
    delete_task_run_use_case,
    list_task_runs,
    retry_task_run_use_case,
    stop_task_run_use_case,
    trigger_full_build_use_case,
    trigger_summarize_use_case,
)
from src.orchestration.tasks.use_case_analyze import (
    transition_session,
    trigger_analyze_use_case,
)
from src.schemas.response import (
    BaseResponse,
    PaginatedData,
    PaginatedResponse,
    PaginationDetails,
)
from src.schemas.task_run import TaskRunResponse

router = APIRouter()


@router.get("/runs", response_model=PaginatedResponse[TaskRunResponse])
def get_task_runs(
    db: DB,
    current_user: CurrentUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    task_type: str | None = None,
    status: str | None = None,
) -> Any:
    rows, total = list_task_runs(
        db,
        page=page,
        page_size=page_size,
        task_type=task_type,
        status=status,
    )
    return PaginatedResponse(
        data=PaginatedData(
            list=[TaskRunResponse.model_validate(row) for row in rows],
            pagination=PaginationDetails(page=page, page_size=page_size, total=total),
        )
    )


@router.delete("/runs/{id}", response_model=BaseResponse[dict])
def delete_task_run(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    result = delete_task_run_use_case(db, task_run_id=id, locale=locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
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
    return BaseResponse(data=result.payload)


@router.post("/runs/{id}/retry", response_model=BaseResponse[dict])
def retry_task_run(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    container: ContainerDep,
    id: int,
) -> Any:
    result: RetryTaskRunResult = retry_task_run_use_case(
        db=db,
        task_run_id=id,
        locale=locale,
        container=container,
    )
    if result.error_code != 0:
        data = {"task_id": result.task_id} if result.task_id else None
        return BaseResponse(code=result.error_code, message=result.error_message, data=data)
    return BaseResponse(data={"task_id": result.task_id})


@router.post("/{id}/build/full", response_model=BaseResponse[dict])
def trigger_full_build(
    db: DB, current_user: CurrentUser, locale: Locale, orchestrator: Orchestrator, id: int
) -> Any:
    """Trigger a full session build for a video source."""
    result = trigger_full_build_use_case(
        db,
        source_id=id,
        locale=locale,
        orchestrator=orchestrator,
    )
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data={"task_id": result.task_id})


@router.post("/analyze/{session_id}", response_model=BaseResponse[dict])
def trigger_analyze(
    db: DB, current_user: CurrentUser, locale: Locale, orchestrator: Orchestrator, session_id: int
) -> Any:
    """Trigger AI analysis for a sealed video session.

    ``transition_session`` is forwarded from this module's namespace (never
    called here) so the HTTP-level race contract test keeps a single patchable
    seam onto the session state machine.
    """
    result = trigger_analyze_use_case(
        db,
        session_id=session_id,
        locale=locale,
        orchestrator=orchestrator,
        transition_session=transition_session,
    )
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data={"task_id": result.task_id})


@router.post("/summarize", response_model=BaseResponse[dict])
def trigger_summarize(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    orchestrator: Orchestrator,
    target_date: str | None = None,
) -> Any:
    """Trigger daily summary generation. Date format: YYYY-MM-DD"""
    result = trigger_summarize_use_case(
        db,
        target_date=target_date,
        locale=locale,
        orchestrator=orchestrator,
    )
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data={"task_id": result.task_id})
