"""Video source write lifecycle: CRUD, pause/resume, connectivity test, delete guards.

The ``video_sources`` routes used to perform the row lookup, the mutation, the
validate-snapshot invalidation, the running-task / retained-history delete
guards and every ``commit()`` inline. Those are business rules, so they live
here; each function owns its transaction boundary (commit on success, nothing
written when a guard rejects) and returns a :class:`SourceResult` the endpoint
maps onto ``BaseResponse``.

Delete keeps the two protections the product contract depends on:

* a source with a live ``SESSION_BUILD`` task or an ``ANALYZING`` session cannot
  be removed (``4004`` + ``source.has_running_task``);
* a source whose event history is retained cannot be removed (``4004`` +
  ``source.has_retained_history``) — see the ``event_record.source_id``
  ``RESTRICT`` rule from migration ``20260826_0017``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from src.core.i18n import t
from src.domain.enums import ValidationStatus
from src.models.event_record import EventRecord
from src.models.video_source import VideoSource
from src.services.source_deletion import delete_source_with_sessions
from src.services.video_source_policy import is_source_type_supported
from src.services.video_source_status import build_video_source_status
from src.services.video_source_task_guard import find_running_source_task_type
from src.services.video_source_validator import validate_video_source_path

#: ``BusinessCode`` values re-declared as literals: the API enum must not be
#: imported from the service layer.
NOT_FOUND = 4002
UNPROCESSABLE_ENTITY = 4004


@dataclass(frozen=True)
class SourceResult:
    """Outcome of a source lifecycle operation.

    * ``error_code`` — ``0`` on success, ``4002`` unknown source, ``4004`` guard;
    * ``payload`` — the response ``data`` for dict-shaped endpoints;
    * ``source`` — the persisted row for ``VideoSourceResponse`` endpoints.
    """

    error_code: int = 0
    error_message: str = ""
    payload: dict[str, Any] | None = None
    source: VideoSource | None = None


def create_source(db: Session, fields: dict[str, Any]) -> SourceResult:
    """Insert a source from schema-validated fields, then commit and refresh."""

    source = VideoSource(**fields)
    db.add(source)
    db.commit()
    db.refresh(source)
    return SourceResult(source=source)


def update_source(
    db: Session,
    *,
    source_id: int,
    updates: dict[str, Any],
    locale: str,
) -> SourceResult:
    """Apply a partial update, invalidating a stale connectivity snapshot.

    ``updates`` must already be narrowed to explicitly-set fields
    (``model_dump(exclude_unset=True)``), so an omitted key is never written.
    Changing ``source_type`` or ``config_json`` makes the cached
    ``last_validate_*`` snapshot meaningless, so it is cleared — the UI then
    re-runs the connection test.
    """

    source = _load_source(db, source_id)
    if source is None:
        return SourceResult(error_code=NOT_FOUND, error_message=t("source.not_found", locale))

    old_source_type = source.source_type
    old_config_json = source.config_json

    for key, value in updates.items():
        setattr(source, key, value)

    if old_source_type != source.source_type or old_config_json != source.config_json:
        source.last_validate_status = None
        source.last_validate_message = None
        source.last_validate_at = None

    db.commit()
    db.refresh(source)
    return SourceResult(source=source)


def pause_source(db: Session, *, source_id: int, locale: str) -> SourceResult:
    """Mark a source paused (heartbeat stops dispatching scans for it)."""

    source = _load_source(db, source_id)
    if source is None:
        return SourceResult(error_code=NOT_FOUND, error_message=t("source.not_found", locale))

    source.source_paused = True
    source.paused_at = datetime.now(timezone.utc)
    db.commit()
    return SourceResult(payload={"source_id": source_id, "source_paused": True})


def resume_source(db: Session, *, source_id: int, locale: str) -> SourceResult:
    """Clear the paused flag and its timestamp."""

    source = _load_source(db, source_id)
    if source is None:
        return SourceResult(error_code=NOT_FOUND, error_message=t("source.not_found", locale))

    source.source_paused = False
    source.paused_at = None
    db.commit()
    return SourceResult(payload={"source_id": source_id, "source_paused": False})


def delete_source(db: Session, *, source_id: int, locale: str) -> SourceResult:
    """Delete a source with its event-free sessions, guarded by two protections.

    Rejections write nothing (no commit), matching the legacy route:

    * unknown source → ``4002``;
    * running scan / analyzing session → ``4004`` (``source.has_running_task``);
    * retained event history → ``4004`` (``source.has_retained_history``).
    """

    source = _load_source(db, source_id)
    if source is None:
        return SourceResult(error_code=NOT_FOUND, error_message=t("source.not_found", locale))

    running_task_type = find_running_source_task_type(db, source_id)
    if running_task_type is not None:
        return SourceResult(
            error_code=UNPROCESSABLE_ENTITY,
            error_message=t("source.has_running_task", locale, task_type=running_task_type),
        )

    has_retained_history = (
        db.query(EventRecord.id).filter(EventRecord.source_id == source_id).first()
    )
    if has_retained_history is not None:
        return SourceResult(
            error_code=UNPROCESSABLE_ENTITY,
            error_message=t("source.has_retained_history", locale),
        )

    delete_source_with_sessions(db, source)
    db.commit()
    return SourceResult(payload={})


def run_source_connection_test(db: Session, *, source_id: int, locale: str) -> SourceResult:
    """Probe the configured ``root_path`` and persist the validation snapshot.

    The snapshot is written for both outcomes (success and failure), and an
    unsupported ``source_type`` demotes an otherwise-readable path to
    ``failed`` with the ``unsupported source type: <type>`` message — the
    scheduler refuses to scan types it cannot parse.
    """

    source = _load_source(db, source_id)
    if source is None:
        return SourceResult(error_code=NOT_FOUND, error_message=t("source.not_found", locale))

    config = source.config_json if isinstance(source.config_json, dict) else {}
    root_path = str(config.get("root_path") or "")
    result = validate_video_source_path(root_path)

    result_success = result.valid
    source.last_validate_status = (
        ValidationStatus.SUCCESS if result.valid else ValidationStatus.FAILED
    )
    if result.valid and not is_source_type_supported(source.source_type):
        result_success = False
        source.last_validate_status = ValidationStatus.FAILED
        source.last_validate_message = f"unsupported source type: {source.source_type}"
    else:
        source.last_validate_message = result.message
    source.last_validate_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(source)

    return SourceResult(
        payload={
            "success": result_success,
            "message": source.last_validate_message,
            "file_count": result.file_count,
            "latest_file_time": result.latest_file_time,
            "earliest_file_time": result.earliest_file_time,
            "last_validate_status": source.last_validate_status,
            "last_validate_message": source.last_validate_message,
            "last_validate_at": source.last_validate_at,
        }
    )


def fetch_source_status(db: Session, *, source_id: int, locale: str) -> SourceResult:
    """Return one source's status payload (``4002`` when the source is gone)."""

    source = _load_source(db, source_id)
    if source is None:
        return SourceResult(error_code=NOT_FOUND, error_message=t("source.not_found", locale))

    return SourceResult(payload=build_video_source_status(db=db, source_id=source_id))


def _load_source(db: Session, source_id: int) -> VideoSource | None:
    return db.query(VideoSource).filter(VideoSource.id == source_id).first()


__all__ = [
    "NOT_FOUND",
    "UNPROCESSABLE_ENTITY",
    "SourceResult",
    "create_source",
    "delete_source",
    "fetch_source_status",
    "pause_source",
    "resume_source",
    "run_source_connection_test",
    "update_source",
]
