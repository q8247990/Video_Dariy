"""HTTP byte-range parsing and streaming helpers for media endpoints."""

from collections.abc import Iterator
from typing import IO

from fastapi import HTTPException, Request, status

from src.api.deps import Locale
from src.core.i18n import t


def _clamp_range_end(byte2: int, file_size: int) -> int:
    """Clamp the inclusive end offset to the last valid byte index."""
    return min(byte2, file_size - 1)


def _parse_byte_range(range_header: str | None, file_size: int) -> tuple[int, int] | None:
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


def _resolve_byte_range(request: Request, locale: Locale, file_size: int) -> tuple[int, int] | None:
    """Parse the request Range header, answering 416 for invalid or unsatisfiable ranges."""
    try:
        return _parse_byte_range(request.headers.get("Range"), file_size)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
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
