"""Session playback assembly: payload building, mode resolution, HLS manifest reads.

Moves the orchestration that ``/media/sessions/...`` routes used to inline:
TTL lookup, file availability (delegated to ``session_video``), signed HLS /
stream URLs and the ``SESSION_PLAYBACK_MODE`` selection, so the endpoint stays
a thin controller.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.i18n import t
from src.models.video_session import VideoSession
from src.services.media_signing import capability_url
from src.services.session_playback import get_or_create_session_hls_manifest
from src.services.session_video import (
    SessionVideoUnavailableError,
    build_session_files_availability,
)
from src.services.system_config_registry import (
    MEDIA_MANIFEST_TTL_SECONDS,
    MEDIA_SEGMENT_TTL_SECONDS,
    get_configs,
)

#: ``playback_url`` selection modes (``SESSION_PLAYBACK_MODE``).
_PLAYBACK_MODES = frozenset({"hls_index_only", "merged_stream", "direct_file"})


def resolve_playback_url(
    *,
    configured_mode: str,
    session_id: int,
    files_data: list[dict[str, Any]],
    segment_ttl_seconds: int,
    hls_url: str,
) -> tuple[str, str | None]:
    """Return ``(mode, playback_url)`` for the configured playback mode.

    Unknown modes fall back to ``merged_stream``. ``direct_file`` points at
    the first available segment; ``merged_stream`` at the concatenated
    session stream. ``hls_index_only`` is kept selectable but is not the
    default: its playlist exposes whole (non-fragmented) MP4 files, which
    MSE/hls.js cannot append.
    """
    mode = configured_mode.strip().lower()
    if mode not in _PLAYBACK_MODES:
        mode = "merged_stream"

    if mode == "merged_stream":
        return mode, capability_url(
            f"/media/sessions/{session_id}/stream",
            "session_stream",
            session_id,
            segment_ttl_seconds,
        )
    if mode == "direct_file":
        first_available = next((fd for fd in files_data if fd["available"]), None)
        candidate = first_available["stream_url"] if first_available else None
        return mode, candidate if isinstance(candidate, str) else None
    return mode, hls_url


def build_session_playback_payload(db: Session, session_id: int) -> dict[str, Any] | None:
    """Assemble the ``/playback`` data dict, or ``None`` when the session is unknown.

    Availability (per-file ``available`` / ``unavailable_reason`` / ``missing_at``
    and the session-level rollup) is resolved by the ``session_video`` service,
    which also persists the MARK_MISSING side effect for vanished files.
    """
    session = db.query(VideoSession).filter(VideoSession.id == session_id).first()
    if session is None:
        return None

    ttl_config = get_configs(db, (MEDIA_SEGMENT_TTL_SECONDS, MEDIA_MANIFEST_TTL_SECONDS))
    segment_ttl_seconds = int(ttl_config[MEDIA_SEGMENT_TTL_SECONDS])
    manifest_ttl_seconds = int(ttl_config[MEDIA_MANIFEST_TTL_SECONDS])

    files_data, availability = build_session_files_availability(
        db, session, segment_ttl_seconds=segment_ttl_seconds
    )

    hls_url = capability_url(
        f"/media/sessions/{session.id}/hls/index.m3u8",
        "session_hls",
        session.id,
        manifest_ttl_seconds,
    )
    mode, playback_url = resolve_playback_url(
        configured_mode=settings.SESSION_PLAYBACK_MODE,
        session_id=session.id,
        files_data=files_data,
        segment_ttl_seconds=segment_ttl_seconds,
        hls_url=hls_url,
    )

    return {
        "session_id": session.id,
        "session_start_time": session.session_start_time,
        "session_end_time": session.session_end_time,
        "playback_mode": mode,
        "playback_url": playback_url,
        "hls_url": hls_url,
        "files": files_data,
        "availability": availability,
    }


def read_session_hls_manifest_content(db: Session, session_id: int, locale: str) -> str:
    """Return the session's HLS manifest text, translating failures to HTTP errors."""
    session = db.query(VideoSession).filter(VideoSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail=t("session.not_found", locale))

    try:
        manifest_info = get_or_create_session_hls_manifest(db, session_id)
    except SessionVideoUnavailableError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    if not manifest_info.manifest_path.exists():
        raise HTTPException(status_code=404, detail=t("media.hls_manifest_not_found", locale))

    try:
        content = manifest_info.manifest_path.read_text(encoding="utf-8")
    except OSError as e:
        raise HTTPException(
            status_code=500, detail=t("media.hls_read_failed", locale, error=e)
        ) from e
    return content
