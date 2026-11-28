"""HTTP client for the out-of-process frame sampler service.

The client POSTs a sampling request to ``{frame_sampler_url}/sample`` and
parses the 200 response into :class:`src.services.frame_sampling.FrameSet`
value types. Both sides of the wire are defined once, in
``packages/frame_sampling_contract`` (``SampleRequest`` / ``SampleResponse``);
this module builds and validates through those models and keeps no local
payload definitions. The sampler is a single container, so the client applies
two protective behaviours:

1. **Retries with deterministic backoff.** 5xx responses, connection
    errors and timeouts are retried at most twice (3 attempts total) with
    fixed 0.2s / 0.4s backoff — no jitter, so behaviour is reproducible in
    tests and in the (offline) deployment. 4xx responses (400 input/param
    error, 422 undecodable video) are *never* retried: they are
    configuration/input errors that will not self-heal, and the sampler's
    ``detail`` text is surfaced verbatim (truncated to 300 chars).

2. **Strict response parsing.** The 200 payload is validated against the
    shared :class:`frame_sampling_contract.SampleResponse` model (missing
    keys, non-list shapes, invalid base64, non-ascending timestamps all fail
    validation), which raises :class:`SamplerUnavailable` rather than
    silently dropping frames: a partially sampled session is worse than a
    failed sub-chunk, which the checkpoint machinery can re-run. Extra keys
    the sampler may still send (``candidates``, ``duration_seconds``) are
    ignored (``extra="ignore"`` in the contract).

**No client-side concurrency bound.** There is deliberately no semaphore
in this client: :func:`build_frame_set` constructs a fresh
:class:`FrameSamplerClient` per call, so any per-instance bound would never
see more than one in-flight request. Real parallelism is already bounded
by the Celery worker concurrency (one analysis sub-chunk per worker
thread).

**Lease invariant.** A sampler call is followed by the LLM vision call
inside one leased analysis sub-chunk; together they must fit inside
``ANALYSIS_LEASE_SECONDS`` (300s). The default sampler timeout
(:data:`DEFAULT_TIMEOUT_SECONDS`, 120s) therefore leaves at least 60s of
headroom: ``120 + 60 < 300``. Tests pin this inequality so a config
drift cannot silently starve the LLM call of lease time.
"""

from __future__ import annotations

import base64
import logging
import time
from dataclasses import dataclass
from typing import Any, Final, cast

import httpx
from frame_sampling_contract import SampleRequest, SampleResponse, SamplingMode
from pydantic import ValidationError
from sqlalchemy.orm import Session

from src.db.session import task_db_session
from src.services.frame_sampling.budget import FramePlan
from src.services.frame_sampling.policy import (
    VALID_SAMPLING_MODES,
    FramePolicy,
    parse_frame_policy,
)
from src.services.frame_sampling.types import FrameSample, FrameSet
from src.services.system_config_registry import (
    FRAME_SAMPLER_ENABLED,
    FRAME_SAMPLER_TIMEOUT_SECONDS,
    FRAME_SAMPLER_URL,
    get_configs,
)

logger = logging.getLogger(__name__)

#: Default ``frame_sampler_timeout_seconds`` registry value; the lease
#: invariant test pins ``DEFAULT_TIMEOUT_SECONDS + 60 < ANALYSIS_LEASE_SECONDS``.
DEFAULT_TIMEOUT_SECONDS: Final[float] = 120.0

#: Total attempts per sample call (1 initial + 2 retries).
_MAX_ATTEMPTS: Final[int] = 3

#: Deterministic backoff between attempts (no jitter), indexed by attempt-1.
_RETRY_BACKOFF_SECONDS: Final[tuple[float, ...]] = (0.2, 0.4)

#: Sampler 4xx detail text is surfaced truncated to this many characters.
_DETAIL_MAX_CHARS: Final[int] = 300


class SamplerDisabled(RuntimeError):
    """The frame sampler is not available for this call and no request is sent.

    Raised when the sampler feature flag is off (system config
    ``frame_sampler_enabled`` / provider policy) or the provider is in
    video input mode. Callers must treat this as a hard stop for the
    image path — there is no fallback that fabricates frames.
    """


class SamplerUnavailable(RuntimeError):
    """The sampler request could not be completed.

    Carries diagnostic context:

    - ``last_status``: last HTTP status seen (``None`` when the failure was
      a transport error, e.g. connect error / timeout, or no request was
      sent, e.g. blank URL).
    - ``attempts``: number of attempts actually made (0 for fast-fail
      cases such as a blank URL).
    """

    def __init__(self, message: str, *, last_status: int | None = None, attempts: int = 0) -> None:
        super().__init__(message)
        self.last_status = last_status
        self.attempts = attempts


@dataclass(frozen=True)
class FrameSamplerSettings:
    """Runtime settings for the frame sampler client (system-config backed)."""

    enabled: bool
    url: str
    timeout_seconds: float


def load_frame_sampler_settings(db: Session) -> FrameSamplerSettings:
    """Read the frame sampler settings from the system-config registry.

    Defaults (when no row is stored): ``enabled=False``, ``url=""``,
    ``timeout_seconds=120``.
    """
    values = get_configs(
        db,
        (
            FRAME_SAMPLER_ENABLED,
            FRAME_SAMPLER_URL,
            FRAME_SAMPLER_TIMEOUT_SECONDS,
        ),
    )
    return FrameSamplerSettings(
        enabled=bool(values[FRAME_SAMPLER_ENABLED]),
        url=str(values[FRAME_SAMPLER_URL]),
        timeout_seconds=float(values[FRAME_SAMPLER_TIMEOUT_SECONDS]),
    )


def _validation_reason(exc: ValidationError) -> str:
    """Summarise contract validation errors as ``loc: msg`` pairs.

    Only ``loc`` and ``msg`` are rendered — never the offending ``input`` —
    so a malformed frame payload cannot be echoed into the error text (and
    from there into TaskRun details or logs).
    """
    parts: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(component) for component in error["loc"])
        parts.append(f"{loc}: {error['msg']}" if loc else str(error["msg"]))
    return "; ".join(parts) or "payload failed contract validation"


class FrameSamplerClient:
    """httpx-based client for the frame sampler service.

    Thread-safe: a single instance may be shared by worker threads.

    ``transport`` is an injection point for tests (``httpx.MockTransport``);
    in production the default network transport is used.
    """

    def __init__(
        self,
        settings: FrameSamplerSettings,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport
        #: Number of attempts made by the most recent :meth:`sample` call
        #: (updated on success; failures expose the same count on the
        #: raised :class:`SamplerUnavailable`).
        self.last_attempts: int = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def sample(
        self,
        *,
        video_path: str,
        policy: FramePolicy,
        plan: FramePlan,
        mode: str,
    ) -> FrameSet:
        """Acquire one :class:`FrameSet` from the sampler for ``video_path``.

        Raises:
            SamplerDisabled: the sampler is disabled (no request sent).
            SamplerUnavailable: blank URL, exhausted retries, a 4xx
                rejection, or a malformed 200 response.
            ValueError: ``mode`` is not one of the contract modes.
        """
        if not self._settings.enabled:
            raise SamplerDisabled(
                "frame sampler is disabled; enable it via system config frame_sampler_enabled"
            )
        url = self._settings.url.strip()
        if not url:
            raise SamplerUnavailable("frame sampler URL is not configured")
        if mode not in VALID_SAMPLING_MODES:
            raise ValueError(
                f"unknown sampling mode: {mode!r}; expected one of {VALID_SAMPLING_MODES}"
            )

        endpoint = url.rstrip("/") + "/sample"
        body = self._build_request_body(video_path=video_path, policy=policy, plan=plan, mode=mode)

        last_status: int | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                response = self._post(endpoint, body)
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                last_status = None
                if attempt < _MAX_ATTEMPTS:
                    logger.warning(
                        "frame sampler request failed (%s: %s), attempt %d/%d; retry in %.1fs",
                        type(exc).__name__,
                        exc,
                        attempt,
                        _MAX_ATTEMPTS,
                        _RETRY_BACKOFF_SECONDS[attempt - 1],
                    )
                    time.sleep(_RETRY_BACKOFF_SECONDS[attempt - 1])
                    continue
                raise SamplerUnavailable(
                    f"frame sampler unreachable after {attempt} attempts "
                    f"({type(exc).__name__}: {exc})",
                    last_status=None,
                    attempts=attempt,
                ) from exc

            if response.status_code == 200:
                self.last_attempts = attempt
                return self._parse_response(response, status=response.status_code, attempt=attempt)

            last_status = response.status_code
            if 500 <= response.status_code < 600:
                if attempt < _MAX_ATTEMPTS:
                    logger.warning(
                        "frame sampler returned HTTP %d, attempt %d/%d; retrying in %.1fs",
                        response.status_code,
                        attempt,
                        _MAX_ATTEMPTS,
                        _RETRY_BACKOFF_SECONDS[attempt - 1],
                    )
                    time.sleep(_RETRY_BACKOFF_SECONDS[attempt - 1])
                    continue
                raise SamplerUnavailable(
                    f"frame sampler unavailable after {attempt} attempts (last HTTP {last_status})",
                    last_status=last_status,
                    attempts=attempt,
                )

            # 4xx (and any other non-200): configuration/input error,
            # never retried — surface the sampler's detail verbatim.
            detail = self._extract_detail(response)
            raise SamplerUnavailable(
                f"frame sampler rejected the request (HTTP {last_status}): {detail}",
                last_status=last_status,
                attempts=attempt,
            )

        # Unreachable: the loop above always returns or raises.
        raise SamplerUnavailable(  # pragma: no cover
            "frame sampler request loop exited unexpectedly",
            last_status=last_status,
            attempts=_MAX_ATTEMPTS,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _post(self, endpoint: str, body: dict[str, Any]) -> httpx.Response:
        with httpx.Client(
            timeout=self._settings.timeout_seconds, transport=self._transport
        ) as client:
            return client.post(endpoint, json=body)

    @staticmethod
    def _build_request_body(
        *, video_path: str, policy: FramePolicy, plan: FramePlan, mode: str
    ) -> dict[str, Any]:
        """Map ``policy`` + ``plan`` + ``mode`` onto the contract request model.

        ``frame_sampling_contract.SampleRequest`` is the single source for the
        wire field names, constraints and — crucially — the field order:
        ``model_dump()`` emits the historical ``_build_request_body`` key
        order, so the serialized request body stays byte-identical on the
        wire. Older samplers ignore unknown keys (``extra="ignore"``), so the
        three activity-gate keys are always sent.

        ``max_frames`` is the budgeted frame count (``plan.frames``); the
        plan's client-side ``timestamps`` are intentionally not sent — the
        sampler spreads its own samples across the full clip. The keyframe
        tunables (``mad_threshold`` / ``periodic_anchor_seconds``) are sent
        for every mode; the sampler only consults them in ``keyframe`` mode.
        """
        request = SampleRequest(
            video_path=video_path,
            probe_fps=policy.probe_fps,
            min_frames=policy.min_frames,
            max_frames=plan.frames,
            max_edge=policy.max_edge,
            jpeg_quality=policy.jpeg_quality,
            # sample() rejected every mode outside the contract's mode tuple
            # before reaching this point.
            mode=cast(SamplingMode, mode),
            dedupe_phash_distance=policy.dedupe_phash_distance,
            window_pre_seconds=policy.window_pre_seconds,
            window_post_seconds=policy.window_post_seconds,
            max_event_windows=policy.max_event_windows,
            mad_threshold=policy.mad_threshold,
            periodic_anchor_seconds=policy.periodic_anchor_seconds,
            activity_gate=policy.activity_gate,
            static_change_ratio=policy.static_change_ratio,
            static_max_frames=policy.static_max_frames,
        )
        return request.model_dump()

    @staticmethod
    def _extract_detail(response: httpx.Response) -> str:
        """Best-effort extraction of the sampler's 4xx ``detail`` (truncated)."""
        try:
            data = response.json()
        except (ValueError, httpx.DecodingError):
            data = None
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:_DETAIL_MAX_CHARS]
        if detail is not None:
            return str(detail)[:_DETAIL_MAX_CHARS]
        text = response.text.strip()
        return (text or "no error detail returned")[:_DETAIL_MAX_CHARS]

    @staticmethod
    def _parse_response(response: httpx.Response, *, status: int, attempt: int) -> FrameSet:
        """Parse a 200 response into a :class:`FrameSet`; reject malformed payloads."""

        def malformed(reason: str) -> SamplerUnavailable:
            return SamplerUnavailable(
                f"frame sampler returned a malformed response: {reason}",
                last_status=status,
                attempts=attempt,
            )

        try:
            payload = response.json()
        except (ValueError, httpx.DecodingError) as exc:
            raise malformed(f"body is not valid JSON ({exc})") from exc
        if not isinstance(payload, dict):
            raise malformed("body is not a JSON object")

        # Frozen legacy wording: the old parser rejected a missing/non-list
        # ``frames`` key before touching anything else, and that exact message
        # is pinned by the wire golden tests.
        if not isinstance(payload.get("frames"), list):
            raise malformed("'frames' is missing or not a list")

        try:
            parsed = SampleResponse.model_validate(payload)
        except ValidationError as exc:
            raise malformed(_validation_reason(exc)) from exc

        frames = tuple(
            FrameSample(
                t_seconds=frame.t_seconds,
                jpeg_bytes=base64.b64decode(frame.jpeg_base64),
            )
            for frame in parsed.frames
        )
        return FrameSet(
            frames=frames,
            source="sampler",
            elapsed_ms=parsed.elapsed_ms,
        )


def build_frame_set(
    provider: Any,
    video_path: str,
    plan: FramePlan,
    *,
    db: Session | None = None,
    policy: FramePolicy | None = None,
) -> FrameSet:
    """Build a :class:`FrameSet` for one analysis sub-chunk (pure transport).

    The vision input-mode guard lives in the coordinating layer
    (:func:`src.infrastructure.frame_sampler.acquire.acquire_frame_set`), not
    here: this function is the transport that maps a policy + plan onto the
    sampler HTTP request and parses the response.

    1. resolve the sampling policy — use ``policy`` when the caller already
       parsed one (acquire parses once for the cache key and forwards it),
       otherwise parse from ``provider``; its ``mode`` field is sent to the
       sampler as-is (legacy ``preset`` configs are mapped to a mode by
       :func:`parse_frame_policy` with a warning);
    2. load the sampler settings from the system-config registry (using
       ``db`` when provided, otherwise a fresh :func:`task_db_session`,
       the same pattern the Celery task wrappers use);
    3. call the sampler client and return the parsed :class:`FrameSet`.
    """
    resolved_policy = policy if policy is not None else parse_frame_policy(provider)
    sample_mode = resolved_policy.mode

    if db is not None:
        settings = load_frame_sampler_settings(db)
    else:
        with task_db_session() as session:
            settings = load_frame_sampler_settings(session)

    client = FrameSamplerClient(settings)
    return client.sample(video_path=video_path, policy=resolved_policy, plan=plan, mode=sample_mode)
