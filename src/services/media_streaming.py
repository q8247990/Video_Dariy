"""Byte-range streaming and stream-target resolution for the ``/media`` endpoints.

Owns the byte-range algorithm (RFC 7233 parsing, 206 / 416 construction and
the chunked streaming generator) plus the file-resolution guards that the
``/media`` endpoints used to inline; the ``src.api.media_range`` module was
folded into this service. The capability gate itself lives in
``src.api.media_capability`` (shared with ``home_profile``).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import IO

from fastapi import HTTPException, status
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session

from src.core.i18n import t
from src.models.video_file import VideoFile
from src.models.video_session import VideoSession
from src.services.media_signing import MediaCapability
from src.services.session_video import (
    SessionVideoUnavailableError,
    ensure_merged_video,
    is_file_in_session,
    mark_missing_video_file,
    resolve_video_file_path,
)


def no_store_headers() -> dict[str, str]:
    """Return the ``Cache-Control: no-store`` header set every media response carries."""
    return {"Cache-Control": "no-store"}


def verify_file_session_scope(db: Session, file_id: int, capability: MediaCapability) -> None:
    """Reject cross-session capability tokens for per-file streams with 403."""
    if capability.session_parent_id is None:
        return
    if not is_file_in_session(db, capability.session_parent_id, file_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid media capability"
        )


def _clamp_range_end(byte2: int, file_size: int) -> int:
    """Clamp the inclusive end offset to the last valid byte index."""
    return min(byte2, file_size - 1)


def parse_byte_range(range_header: str | None, file_size: int) -> tuple[int, int] | None:
    """Parse an RFC 7233 ``bytes`` Range header into inclusive offsets.

    Returns ``(start, end)`` for a satisfiable range, or ``None`` when the
    request carries no Range header. Raises ``ValueError`` when the header is
    malformed or the requested range cannot be satisfied by the file; the
    stream endpoints translate that into HTTP 416.
    """
    if not range_header:
        return None
    if not range_header.startswith("bytes="):
        raise ValueError("unsupported Range unit")
    if file_size == 0:
        raise ValueError("range not satisfiable")
    start_text, sep, end_text = range_header.removeprefix("bytes=").partition("-")
    if sep == "":
        raise ValueError("malformed Range header")

    if start_text == "":
        # Suffix range spec (RFC 7233 §3.1): the final N bytes of the file.
        try:
            suffix = int(end_text)
        except ValueError:
            raise ValueError("malformed Range header") from None
        if suffix <= 0:
            raise ValueError("range not satisfiable")
        return max(0, file_size - suffix), _clamp_range_end(file_size - 1, file_size)

    try:
        start = int(start_text)
    except ValueError:
        raise ValueError("malformed Range header") from None
    end = file_size - 1 if end_text == "" else int(end_text)
    if start >= file_size or end < start:
        raise ValueError("range not satisfiable")
    return start, _clamp_range_end(end, file_size)


def resolve_byte_range(
    range_header: str | None, locale: str, file_size: int
) -> tuple[int, int] | None:
    """Parse the request Range header, answering 416 for invalid or unsatisfiable ranges."""
    try:
        return parse_byte_range(range_header, file_size)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            detail=t("media.range_not_satisfiable", locale),
            headers={"Content-Range": f"bytes */{file_size}"},
        ) from None


def send_bytes_range_requests(
    file_obj: IO[bytes], start: int, end: int, chunk_size: int = 1024 * 1024
) -> Iterator[bytes]:
    """Stream a byte range from ``file_obj``. Stops cleanly at EOF or end offset."""
    with file_obj as f:
        f.seek(start)
        while True:
            pos = f.tell()
            if pos > end:
                break
            chunk = f.read(min(chunk_size, end - pos + 1))
            if not chunk:
                break
            yield chunk


def build_streaming_file_response(
    path: str | Path, range_header: str | None, locale: str
) -> FileResponse | StreamingResponse:
    """Serve ``path`` whole (200) or sliced (206) per the request Range header.

    Shared by the per-file and merged-session stream endpoints: the file size
    is taken from disk, an unsatisfiable range yields 416 with
    ``Content-Range: bytes */<size>``, and a satisfiable range yields a
    chunked ``StreamingResponse`` with the exact 206 header set.
    """
    file_size = os.path.getsize(path)
    byte_range = resolve_byte_range(range_header, locale, file_size)

    if byte_range is None:
        return FileResponse(os.fspath(path), media_type="video/mp4", headers=no_store_headers())

    byte1, byte2 = byte_range
    length = byte2 - byte1 + 1
    headers = {
        "Content-Range": f"bytes {byte1}-{byte2}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Type": "video/mp4",
        **no_store_headers(),
    }

    return StreamingResponse(
        send_bytes_range_requests(open(path, "rb"), byte1, byte2),
        status_code=206,
        headers=headers,
    )


def load_streamable_video_file_path(db: Session, file_id: int, locale: str) -> Path:
    """Resolve the physical path of ``file_id`` for streaming.

    Marks the row missing (and commits) when the physical file disappeared,
    mirroring the source-file lifecycle contract, then answers 404.
    """
    video_file = db.query(VideoFile).filter(VideoFile.id == file_id).first()
    if not video_file:
        raise HTTPException(status_code=404, detail=t("media.video_file_not_found", locale))

    path = resolve_video_file_path(video_file)
    if path is None or not path.is_file():
        mark_missing_video_file(video_file)
        db.commit()
        raise HTTPException(status_code=404, detail=t("media.physical_file_not_found", locale))
    return path


def resolve_session_merged_stream_path(db: Session, session_id: int, locale: str) -> str:
    """Ensure the merged session video exists and return its filesystem path."""
    session = db.query(VideoSession).filter(VideoSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail=t("session.not_found", locale))

    try:
        path = ensure_merged_video(db, session_id)
    except SessionVideoUnavailableError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=t("media.merged_video_not_found", locale))
    return path
