"""Video source read paths: list filters, ``ids=`` CSV parsing and batch status.

The ``video_sources`` routes used to build their own SQLAlchemy queries and
parse the ``source_ids`` CSV inline. Filter semantics and the CSV contract
(whitespace-tolerant segments, non-numeric segment → business code ``4001``)
are business rules and live here; the endpoint only maps the outcome onto
``BaseResponse`` / ``PaginatedResponse``.

Nothing in this module writes; commits stay out of read paths.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from src.core.i18n import t
from src.models.video_source import VideoSource
from src.services.video_source_status import build_video_sources_status_map

#: ``BusinessCode.CONFLICT`` — re-declared as a literal because the API enum
#: must not be imported from the service layer.
CONFLICT = 4001


@dataclass(frozen=True)
class SourceIdCsvResult:
    """Outcome of :func:`parse_source_ids_csv`.

    ``error_code`` is ``0`` on success; a non-numeric segment yields ``4001``
    with the offending raw segment interpolated into the message.
    """

    ids: list[int]
    error_code: int = 0
    error_message: str = ""


def parse_source_ids_csv(raw: str, *, locale: str) -> SourceIdCsvResult:
    """Parse a comma-separated id list, keeping order and tolerating blanks.

    Mirrors the legacy route exactly: empty / whitespace-only segments are
    skipped, and the first non-digit segment aborts the whole request.
    """

    parsed_ids: list[int] = []
    for value in raw.split(","):
        segment = value.strip()
        if not segment:
            continue
        if not segment.isdigit():
            return SourceIdCsvResult(
                ids=[],
                error_code=CONFLICT,
                error_message=t("source.invalid_id", locale, id=segment),
            )
        parsed_ids.append(int(segment))

    return SourceIdCsvResult(ids=parsed_ids)


def list_sources(
    db: Session,
    *,
    page: int,
    page_size: int,
    enabled: bool | None = None,
    source_type: str | None = None,
    keyword: str | None = None,
) -> tuple[list[VideoSource], int]:
    """Return the ``(page rows, total)`` pair for the video-source list view.

    ``keyword`` matches ``source_name`` or ``camera_name`` case-insensitively,
    and no explicit ordering is applied — both are long-standing list
    semantics the management UI relies on.
    """

    query = db.query(VideoSource)
    if enabled is not None:
        query = query.filter(VideoSource.enabled == enabled)
    if source_type:
        query = query.filter(VideoSource.source_type == source_type)
    if keyword:
        query = query.filter(
            or_(
                VideoSource.source_name.ilike(f"%{keyword}%"),
                VideoSource.camera_name.ilike(f"%{keyword}%"),
            )
        )

    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return list(rows), int(total)


def fetch_sources_status_batch(db: Session, source_ids: list[int]) -> list[dict[str, Any]]:
    """Build status payloads for ``source_ids`` in request order.

    Unknown ids are dropped (the legacy route skipped them silently), so the
    caller's response only contains sources that still exist.
    """

    status_map = build_video_sources_status_map(db=db, source_ids=source_ids)
    return [status_map[source_id] for source_id in source_ids if source_id in status_map]


__all__ = [
    "CONFLICT",
    "SourceIdCsvResult",
    "fetch_sources_status_batch",
    "list_sources",
    "parse_source_ids_csv",
]
