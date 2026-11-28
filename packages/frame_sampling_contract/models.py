"""Shared ``POST /sample`` wire contract (todo 61).

ONE Pydantic definition of the HTTP boundary between the backend sampler
client (``src/infrastructure/frame_sampler/client.py``) and the sampler
service (``sampler/app/main.py``). Pure pydantic + stdlib: importing
``src.*`` or ``app.*`` from here is forbidden by design — this package sits
below both deployables (ADR 0018 §9: contract unified in
``packages/frame_sampling_contract``).

Fidelity notes (todo 62 migrates both sides and golden-tests against these):

- Field names, types, optionality, defaults, constraints and time units
  (seconds everywhere; ``elapsed_ms`` in milliseconds; JPEG payloads as
  base64 ``str``) mirror the two definitions this package replaces.
- :class:`SampleRequest` declares fields in the historical
  ``FrameSamplerClient._build_request_body`` key order so ``model_dump()``
  serializes byte-identical request bodies. ``sampler/app/main.py`` declares
  the same 16 fields in a different order, which never affects the wire.
- The response validators absorb the client's hand-rolled strict parsing
  (bool-rejecting numbers, finite non-negative ``t_seconds``, valid base64
  via ``base64.b64decode(..., validate=True)``, non-decreasing timestamps,
  ``extra="ignore"`` tolerating the legacy ``candidates`` /
  ``duration_seconds`` keys the old sampler used to send).
"""

from __future__ import annotations

import base64
import binascii
import math
from typing import Annotated, Final, Literal, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

#: Sampling modes accepted on the wire (sampler frame-selection strategies).
SamplingMode = Literal["uniform", "dedupe", "event", "keyframe"]

#: The modes as a runtime-checkable tuple (mirrors ``VALID_SAMPLING_MODES``
#: in ``src/services/frame_sampling/policy.py``).
SAMPLING_MODES: Final[tuple[str, ...]] = get_args(SamplingMode)


def _wire_number(value: object) -> float:
    """Coerce a JSON number to float, rejecting bools (bool is an int subtype)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("must be a finite number")
    return float(value)


def _wire_int(value: object) -> int:
    """Accept only a JSON int (no bool, no numeric string, no integral float)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be an int")
    return value


def _wire_base64(value: object) -> str:
    """Validate a base64 payload exactly like the legacy client parser."""
    if not isinstance(value, str):
        raise ValueError("must be a base64 string")
    try:
        base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"is not valid base64 ({exc})") from exc
    return value


class SampleRequest(BaseModel):
    """Request body for ``POST /sample`` (extra fields are ignored).

    Defaults are the sampler-side service defaults; the backend always sends
    an explicit value for every field (the per-model policy + the budgeted
    frame plan). ``max_frames`` is the budgeted frame count (``plan.frames``),
    not a policy ceiling; the plan's timestamps are intentionally not sent —
    the sampler spreads its own samples across the full clip.
    """

    model_config = ConfigDict(extra="ignore")

    video_path: str = Field(..., min_length=1)
    probe_fps: float = Field(default=2.0, gt=0)
    min_frames: int = Field(default=4, ge=1)
    max_frames: int = Field(default=120, ge=1)
    max_edge: int | None = Field(default=640, ge=1)
    jpeg_quality: int = Field(default=85, ge=1, le=100)
    mode: SamplingMode = "uniform"
    dedupe_phash_distance: int | None = Field(default=None, ge=0)
    window_pre_seconds: float = Field(default=5.0, ge=0)
    window_post_seconds: float = Field(default=10.0, ge=0)
    max_event_windows: int = Field(default=4, ge=1)
    mad_threshold: float = Field(default=1.0, ge=0)
    periodic_anchor_seconds: float = Field(default=8.0, ge=0)
    activity_gate: bool = True
    static_change_ratio: float = Field(default=0.05, ge=0, le=1)
    static_max_frames: int = Field(default=2, ge=1, le=60)


class FrameOut(BaseModel):
    """One selected frame in the ``/sample`` response.

    ``t_seconds``: seconds from clip start (non-negative, finite); ties are
    tolerated because the legacy client only rejected strictly decreasing
    timestamps. ``jpeg_base64``: the complete JPEG (``\\xffxd8...\\xffxd9``)
    encoded as a base64 ``str``.
    """

    model_config = ConfigDict(extra="ignore")

    t_seconds: Annotated[float, BeforeValidator(_wire_number)] = Field(..., ge=0)
    jpeg_base64: Annotated[str, BeforeValidator(_wire_base64)]

    @field_validator("t_seconds")
    @classmethod
    def _t_seconds_is_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("must be a finite number")
        return value


class SampleResponse(BaseModel):
    """Response body for ``POST /sample`` (200).

    ``elapsed_ms``: milliseconds spent by both ffmpeg passes (a JSON int;
    bools are rejected on purpose). Unknown top-level keys (``candidates``,
    ``duration_seconds``) are ignored for compatibility with older samplers.
    """

    model_config = ConfigDict(extra="ignore")

    frames: list[FrameOut]
    elapsed_ms: Annotated[int, BeforeValidator(_wire_int)]

    @model_validator(mode="after")
    def _frames_are_non_decreasing(self) -> "SampleResponse":
        prev_t: float | None = None
        for index, frame in enumerate(self.frames):
            if prev_t is not None and frame.t_seconds < prev_t:
                raise ValueError(
                    f"frames[{index}].t_seconds={frame.t_seconds} is not ascending "
                    f"(previous {prev_t})"
                )
            prev_t = frame.t_seconds
        return self


class SamplerError(BaseModel):
    """Error envelope of every non-200 sampler response: ``{"detail": ...}``.

    ``detail`` is a plain string for ``HTTPException`` rejections (path
    safety, extraction failure, frame-selection budget) and a list of
    FastAPI validation-issue objects (``type`` / ``loc`` / ``msg`` /
    ``input`` / ``ctx``) for schema errors, as produced by
    ``validation_exception_handler`` in ``sampler/app/main.py``.
    """

    model_config = ConfigDict(extra="ignore")

    detail: str | list[dict[str, object]]


__all__ = [
    "SAMPLING_MODES",
    "FrameOut",
    "SamplerError",
    "SampleRequest",
    "SampleResponse",
    "SamplingMode",
]
