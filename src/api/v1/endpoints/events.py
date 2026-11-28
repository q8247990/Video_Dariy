from typing import Any

from fastapi import APIRouter

from src.api.deps import DB, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.api.presenters.event import event_with_session_payload
from src.core.i18n import t
from src.schemas.event import EventDetailResponse
from src.schemas.response import BaseResponse
from src.services.events_query import fetch_event_detail

router = APIRouter()


@router.get("/{id}", response_model=BaseResponse[EventDetailResponse])
def get_event_detail(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    row = fetch_event_detail(db, id)
    if row is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("event.not_found", locale))

    payload = event_with_session_payload(
        row.event,
        row.session,
        source_name=row.source_name,
        camera_name=row.camera_name,
        location_name=row.location_name,
        tags=row.tags,
    )

    return BaseResponse(data=EventDetailResponse.model_validate(payload))
