"""Signed media transport: thin controller over the media service layer.

Routes only declare the HTTP surface (paths, capability/auth dependencies,
status codes and response models). Byte-range parsing and 206/416 streaming,
capability verification, availability resolution and playback-mode selection
live in ``src.services.media_streaming``, ``src.services.media_playback`` and
``src.services.session_video``.
"""

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from src.api.deps import DB, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.api.media_capability import verify_media_capability
from src.core.i18n import t
from src.schemas.response import BaseResponse
from src.services.media_playback import (
    build_session_playback_payload,
    read_session_hls_manifest_content,
)
from src.services.media_streaming import (
    build_streaming_file_response,
    load_streamable_video_file_path,
    no_store_headers,
    resolve_session_merged_stream_path,
    verify_file_session_scope,
)

router = APIRouter()


@router.get("/files/{file_id}/stream", response_model=None)
def stream_video(
    file_id: int, db: DB, locale: Locale, request: Request, token: str | None = Query(default=None)
) -> FileResponse | StreamingResponse:
    capability = verify_media_capability(token, "file", file_id)
    verify_file_session_scope(db, file_id, capability)
    path = load_streamable_video_file_path(db, file_id, locale)
    return build_streaming_file_response(path, request.headers.get("Range"), locale)


@router.get("/sessions/{session_id}/playback", response_model=BaseResponse[dict])
def get_session_playback(
    session_id: int, db: DB, locale: Locale, current_user: CurrentUser
) -> BaseResponse[dict]:
    data = build_session_playback_payload(db, session_id)
    if data is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("session.not_found", locale))
    return BaseResponse(data=data)


@router.get("/sessions/{session_id}/hls/index.m3u8", response_model=None)
def stream_session_hls_manifest(
    session_id: int, db: DB, locale: Locale, token: str | None = Query(default=None)
) -> Response:
    verify_media_capability(token, "session_hls", session_id)
    content = read_session_hls_manifest_content(db, session_id, locale)
    return Response(
        content=content,
        media_type="application/vnd.apple.mpegurl",
        headers=no_store_headers(),
    )


@router.get("/sessions/{session_id}/stream", response_model=None)
def stream_session_merged_video(
    session_id: int,
    db: DB,
    locale: Locale,
    request: Request,
    token: str | None = Query(default=None),
) -> FileResponse | StreamingResponse:
    verify_media_capability(token, "session_stream", session_id)
    path = resolve_session_merged_stream_path(db, session_id, locale)
    return build_streaming_file_response(path, request.headers.get("Range"), locale)
