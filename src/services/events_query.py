"""Event read paths: detail join (event + session + source) and tag loading.

The ``events`` detail route used to assemble its own three-table join plus a
separate tag query inline. The projection rules (inner-join on session and
source so an orphaned event reads as "not found", tags ordered by
``TagDefinition.id`` ascending) are business semantics and live here; the
endpoint only maps the outcome onto the presenter / response schema.

Nothing in this module writes; commits stay out of read paths.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from src.models.event_record import EventRecord
from src.models.event_tag_rel import EventTagRel
from src.models.tag_definition import TagDefinition
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource


@dataclass(frozen=True)
class EventDetailRow:
    """One event joined with its session, source labels and tags.

    ``source_name`` / ``camera_name`` / ``location_name`` are the source
    projection the detail payload exposes; ``tags`` keeps the long-standing
    ``TagDefinition.id`` ascending order.
    """

    event: EventRecord
    session: VideoSession
    source_name: str
    camera_name: str
    location_name: str
    tags: list[TagDefinition]


def fetch_event_detail(db: Session, event_id: int) -> EventDetailRow | None:
    """Return the detail row for ``event_id`` or ``None`` when it does not exist.

    Mirrors the legacy route exactly: the session and source joins are INNER,
    so an event whose session or source row is gone is reported as missing
    (business code ``4002``), never as a partial payload.
    """

    row = (
        db.query(EventRecord, VideoSession, VideoSource)
        .join(VideoSession, EventRecord.session_id == VideoSession.id)
        .join(VideoSource, EventRecord.source_id == VideoSource.id)
        .filter(EventRecord.id == event_id)
        .first()
    )
    if row is None:
        return None

    event, session, source = row

    tags = (
        db.query(TagDefinition)
        .join(EventTagRel, EventTagRel.tag_id == TagDefinition.id)
        .filter(EventTagRel.event_id == event.id)
        .order_by(TagDefinition.id.asc())
        .all()
    )

    return EventDetailRow(
        event=event,
        session=session,
        source_name=source.source_name,
        camera_name=source.camera_name,
        location_name=source.location_name,
        tags=list(tags),
    )


__all__ = ["EventDetailRow", "fetch_event_detail"]
