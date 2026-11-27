from typing import Any

from fastapi import APIRouter

from src.api.deps import DB, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.api.presenters.event import event_with_session_payload
from src.core.i18n import t
from src.models.event_record import EventRecord
from src.models.event_tag_rel import EventTagRel
from src.models.tag_definition import TagDefinition
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.schemas.event import EventDetailResponse
from src.schemas.response import BaseResponse

router = APIRouter()


@router.get("/{id}", response_model=BaseResponse[EventDetailResponse])
def get_event_detail(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    row = (
        db.query(EventRecord, VideoSession, VideoSource)
        .join(VideoSession, EventRecord.session_id == VideoSession.id)
        .join(VideoSource, EventRecord.source_id == VideoSource.id)
        .filter(EventRecord.id == id)
        .first()
    )
    if not row:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("event.not_found", locale))

    event, session, source = row

    tags = (
        db.query(TagDefinition)
        .join(EventTagRel, EventTagRel.tag_id == TagDefinition.id)
        .filter(EventTagRel.event_id == event.id)
        .order_by(TagDefinition.id.asc())
        .all()
    )

    payload = event_with_session_payload(
        event,
        session,
        source_name=source.source_name,
        camera_name=source.camera_name,
        location_name=source.location_name,
        tags=tags,
    )

    return BaseResponse(data=EventDetailResponse.model_validate(payload))
