"""Shared media-capability transport helper for API endpoints.

Wave-4 architecture rule: an endpoint module must not import from another
endpoint module. ``src.api.v1.endpoints.home_profile`` serves signed entity
images and therefore needs the same capability gate as the media endpoints.
``verify_media_capability`` below is kept **verbatim** from
:func:`src.api.v1.endpoints.media.verify_media_capability` so the 401 / 403
status codes, ``detail`` strings and signing semantics stay byte-identical;
the actual crypto still lives in :mod:`src.services.media_signing`.

Todo 44 owns ``src/api/v1/endpoints/media.py`` and should delete that module's
private copy and import from here instead (its ``capability_url`` clone is
already redundant with :func:`src.services.media_signing.capability_url`).
"""

from fastapi import HTTPException, status

from src.services.media_signing import (
    MediaCapability,
    MediaCapabilityError,
    MediaResourceKind,
    MediaSigningService,
)


def verify_media_capability(
    token: str | None,
    resource_kind: MediaResourceKind,
    resource_id: int,
    session_parent_id: int | None = None,
) -> MediaCapability:
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing media capability"
        )

    capability = MediaCapability(
        resource_kind=resource_kind,
        resource_id=resource_id,
        method="GET",
        expires_at=0,
        session_parent_id=session_parent_id,
    )
    try:
        return MediaSigningService.from_settings().verify(token, capability)
    except MediaCapabilityError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid media capability"
        ) from error


__all__ = ["verify_media_capability"]
