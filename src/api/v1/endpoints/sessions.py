from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query

from src.api.deps import DB, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, paginate
from src.api.presenters.event import event_with_session_payload
from src.core.i18n import t
from src.orchestration.query.schemas import SessionListFilters
from src.orchestration.query.service import HomeQueryService
from src.schemas.event import EventResponse
from src.schemas.response import BaseResponse, PaginatedResponse
from src.schemas.session import VideoSessionResponse

router = APIRouter()


@router.get("", response_model=PaginatedResponse[VideoSessionResponse])
def get_sessions(
    db: DB,
    current_user: CurrentUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    source_id: int | None = None,
    analysis_status: str | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> Any:
    service = HomeQueryService(db)
    query = service.session_list_query(
        SessionListFilters(
            source_id=source_id,
            analysis_status=analysis_status,
            start_time=start_time,
            end_time=end_time,
        )
    )
    return paginate(query, page, page_size, VideoSessionResponse)


@router.get("/{id}/events", response_model=BaseResponse[list[EventResponse]])
def get_session_events(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    id: int,
    order: str = "asc",
) -> Any:
    service = HomeQueryService(db)
    session, events = service.list_session_events(id, order=order)
    if session is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("session.not_found", locale))

    payload = [
        EventResponse.model_validate(event_with_session_payload(event, session)) for event in events
    ]
    return BaseResponse(data=payload)
