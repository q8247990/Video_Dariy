"""Video source endpoints — thin transport over the ``video_source_*`` services.

Lookups, mutations, the connectivity-test snapshot rules, the delete guards and
every commit live in :mod:`src.services.video_source_lifecycle` (writes) and
:mod:`src.services.video_source_query` (reads / ``ids=`` parsing). This module
only performs dependency injection and maps service results onto
``BaseResponse`` / ``PaginatedResponse`` envelopes.
"""

from typing import Any

from fastapi import APIRouter, Query

from src.api.deps import DB, CurrentUser, Locale
from src.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from src.schemas.response import (
    BaseResponse,
    PaginatedData,
    PaginatedResponse,
    PaginationDetails,
)
from src.schemas.video_source import (
    VideoPathValidateRequest,
    VideoPathValidateResponse,
    VideoSourceCreate,
    VideoSourceResponse,
    VideoSourceStatusResponse,
    VideoSourceUpdate,
)
from src.services.video_source_lifecycle import (
    create_source,
    delete_source,
    fetch_source_status,
    pause_source,
    resume_source,
    run_source_connection_test,
    update_source,
)
from src.services.video_source_query import (
    fetch_sources_status_batch,
    list_sources,
    parse_source_ids_csv,
)
from src.services.video_source_validator import validate_video_source_path

router = APIRouter()


@router.get("", response_model=PaginatedResponse[VideoSourceResponse])
def get_video_sources(
    db: DB,
    current_user: CurrentUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    enabled: bool | None = None,
    source_type: str | None = None,
    keyword: str | None = None,
) -> Any:
    rows, total = list_sources(
        db,
        page=page,
        page_size=page_size,
        enabled=enabled,
        source_type=source_type,
        keyword=keyword,
    )
    return PaginatedResponse(
        data=PaginatedData(
            list=[VideoSourceResponse.model_validate(row) for row in rows],
            pagination=PaginationDetails(page=page, page_size=page_size, total=total),
        )
    )


@router.get("/status/batch", response_model=BaseResponse[list[VideoSourceStatusResponse]])
def get_video_sources_status_batch(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    source_ids: str,
) -> Any:
    parsed = parse_source_ids_csv(source_ids, locale=locale)
    if parsed.error_code != 0:
        return BaseResponse(code=parsed.error_code, message=parsed.error_message)

    if not parsed.ids:
        return BaseResponse(data=[])

    statuses = fetch_sources_status_batch(db, parsed.ids)
    return BaseResponse(data=[VideoSourceStatusResponse.model_validate(item) for item in statuses])


@router.post("", response_model=BaseResponse[VideoSourceResponse])
def create_video_source(db: DB, current_user: CurrentUser, data: VideoSourceCreate) -> Any:
    result = create_source(db, data.model_dump())
    return BaseResponse(data=VideoSourceResponse.model_validate(result.source))


@router.get("/{id}/status", response_model=BaseResponse[VideoSourceStatusResponse])
def get_video_source_status(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    result = fetch_source_status(db, source_id=id, locale=locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=VideoSourceStatusResponse.model_validate(result.payload))


@router.post("/{id}/pause", response_model=BaseResponse[dict])
def pause_video_source(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    result = pause_source(db, source_id=id, locale=locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=result.payload)


@router.post("/{id}/resume", response_model=BaseResponse[dict])
def resume_video_source(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    result = resume_source(db, source_id=id, locale=locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=result.payload)


@router.put("/{id}", response_model=BaseResponse[VideoSourceResponse])
def update_video_source(
    db: DB, current_user: CurrentUser, locale: Locale, id: int, data: VideoSourceUpdate
) -> Any:
    result = update_source(
        db, source_id=id, updates=data.model_dump(exclude_unset=True), locale=locale
    )
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=VideoSourceResponse.model_validate(result.source))


@router.delete("/{id}", response_model=BaseResponse[dict])
def delete_video_source(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    result = delete_source(db, source_id=id, locale=locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=result.payload)


@router.post("/{id}/test", response_model=BaseResponse[dict])
def test_video_source(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    result = run_source_connection_test(db, source_id=id, locale=locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=result.payload)


@router.post("/validate-path", response_model=BaseResponse[VideoPathValidateResponse])
def validate_path(db: DB, current_user: CurrentUser, payload: VideoPathValidateRequest) -> Any:
    result = validate_video_source_path(payload.path)
    return BaseResponse(
        data=VideoPathValidateResponse(
            valid=result.valid,
            file_count=result.file_count,
            latest_file_time=result.latest_file_time,
            earliest_file_time=result.earliest_file_time,
            message=result.message,
        )
    )
