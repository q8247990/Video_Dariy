# 以此项目纪念我亲爱的糖糖，愿你在喵星，也能看到家里，看到你的栗子哥哥，和永远爱你的爸爸妈妈。
import hmac
import logging
import os
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from src.api.error_status import ResponseStatusMiddleware
from src.api.mcp.server import router as mcp_router
from src.api.v1.api import api_router
from src.core.celery_app import celery_app  # noqa: F401
from src.core.config import settings
from src.core.i18n import get_system_default_locale, normalize_locale
from src.core.logging_config import configure_logging, set_correlation_id
from src.db.init_db import get_current_alembic_revision, get_registered_table_names, init_db
from src.db.readiness import readiness_checks
from src.db.session import engine
from src.domain.errors import DomainError
from src.services.observability.metrics import metrics_snapshot

UVICORN_LOG_CONFIG: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "loggers": {
        "uvicorn": {"handlers": [], "level": "INFO", "propagate": True},
        "uvicorn.error": {"handlers": [], "level": "INFO", "propagate": True},
        "uvicorn.access": {"handlers": [], "level": "INFO", "propagate": True},
        "uvicorn.asgi": {"handlers": [], "level": "INFO", "propagate": True},
    },
}

if "pytest" not in sys.modules:
    configure_logging(process_name=os.getenv("LOGGING_PROCESS", "api"))

logger = logging.getLogger(__name__)


class CorrelationMiddleware(BaseHTTPMiddleware):
    """Assign / propagate a request correlation id into the structured logs.

    Uses the ``X-Request-ID`` header when the caller supplies one,
    otherwise mints a fresh UUID. The id is exposed on the response
    ``X-Request-ID`` header and, via the :data:`CORRELATION_CONTEXT`
    ContextVar, attached to every log line the request emits so a single
    id retrieves the whole request -> outbox -> worker chain.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        supplied = (request.headers.get("X-Request-ID") or "").strip()
        request_id = supplied or str(uuid.uuid4())
        set_correlation_id(request_id)
        request.state.request_id = request_id
        try:
            response = await call_next(request)
        finally:
            set_correlation_id(None)
        response.headers["X-Request-ID"] = request_id
        return response


class LocaleMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        x_locale = (request.headers.get("X-Locale") or "").strip()
        accept_lang = (request.headers.get("Accept-Language") or "").strip()
        raw = x_locale or (accept_lang.split(",")[0].strip() if accept_lang else "")
        if raw:
            locale = normalize_locale(raw)
        else:
            locale = get_system_default_locale()
        request.state.locale = locale
        response = await call_next(request)
        response.headers["Content-Language"] = locale
        return response


def _warn_if_playback_cache_under_video_root() -> None:
    """Warn when the playback cache root sits inside the video root (NAS burn).

    Merged session playback caches are written under ``PLAYBACK_CACHE_ROOT``;
    if that root is nested inside ``VIDEO_ROOT_PATH`` the caches land on the
    NAS video share and inflate it without bound. Both paths are resolved
    (``..`` and symlinks collapsed) before the containment check so a
    symlinked or ``..``-traversing config still triggers. Non-fatal by design:
    the operator is warned, startup proceeds.
    """
    video_root = Path(settings.VIDEO_ROOT_PATH).resolve()
    cache_root = Path(settings.PLAYBACK_CACHE_ROOT).resolve()
    if cache_root != video_root and video_root in cache_root.parents:
        logger.warning(
            "PLAYBACK_CACHE_ROOT (%s) is inside VIDEO_ROOT_PATH (%s); merged "
            "playback caches will be written onto the video share. Move "
            "PLAYBACK_CACHE_ROOT outside the video root to avoid inflating it.",
            cache_root,
            video_root,
        )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    _warn_if_playback_cache_under_video_root()
    init_db()
    yield


app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(LocaleMiddleware)
app.add_middleware(CorrelationMiddleware)
app.add_middleware(ResponseStatusMiddleware)

app.add_middleware(
    CORSMiddleware,
    # Explicit allow-list from config. A wildcard cannot be combined with
    # ``allow_credentials`` (browsers reject it), and same-origin production
    # deployments need no CORS entry at all.
    allow_origins=settings.cors_allow_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
)


@app.exception_handler(DomainError)
async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"code": 4000, "message": str(exc), "data": None},
    )


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"code": 4000, "message": "Request validation failed", "data": None},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    code = 4011 if exc.status_code == status.HTTP_401_UNAUTHORIZED else exc.status_code
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": code, "message": str(exc.detail), "data": None},
        headers=exc.headers,
    )


app.include_router(api_router, prefix=settings.API_V1_STR)
app.include_router(mcp_router)


# ---------------------------------------------------------------------------
# Operational probes — sanctioned transport-layer exemption (IS-3, ADR 0018).
#
# IS-3 places every *business* HTTP entry under ``src/api`` as a thin
# controller and explicitly waives the operational probes at ``main.py``
# level ("运维探针在 main.py 明确豁免"). The five routes below are that
# waiver, in full: ``GET /health``, ``GET /livez``, ``GET /readyz``,
# ``GET /metrics`` and ``GET /health/bootstrap``. They are consumed by
# docker-compose healthchecks and the Nginx edge (``/health``), carry no
# auth/``get_db``/orchestration dependencies, and are intentionally NOT
# business endpoints — moving them under ``src/api`` would only churn the
# frozen monkeypatch anchors ``src.main.readiness_checks``
# (``tests/unit/test_livez_readyz.py``) and ``src.main.metrics_snapshot``
# (``tests/unit/test_metrics_endpoint.py``). The ``api_no_orm_writes`` gate scans
# ``src/api`` only; its reserved ``src/api/ops/`` exclusion path therefore
# stays dormant (todo 52 finalizes the gate matrix).
# ---------------------------------------------------------------------------


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/livez")
def liveness_check() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
def readiness_check() -> JSONResponse:
    checks = readiness_checks()
    ready = all(checks.values())
    payload = {"status": "ready" if ready else "not_ready", "checks": checks}
    if ready:
        return JSONResponse(content=payload)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=payload)


def _require_metrics_token(x_metrics_token: str | None = Header(default=None)) -> None:
    """Gate operational endpoints when ``METRICS_TOKEN`` is configured."""
    expected = settings.METRICS_TOKEN.strip()
    if not expected:
        return
    if not x_metrics_token or not hmac.compare_digest(x_metrics_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid metrics token"
        )


@app.get("/metrics", dependencies=[Depends(_require_metrics_token)])
def metrics_check() -> JSONResponse:
    """Operational metrics: outbox lag, task recovery, checkpoint progress,
    and per-provider frame-sampling acquisition counters.

    The frame-sampling counters are persisted under the
    ``AppRuntimeState`` JSON snapshot key ``frame_sampling_counters``
    (the same app-runtime mechanism as the heartbeat counters — no
    dedicated table, no migration), incremented transactionally with
    each sub-chunk's checkpoint success / failure write. See
    :func:`src.services.observability.metrics.frame_sampling_metrics`
    and :mod:`src.services.frame_sampling.counters`.
    """
    return JSONResponse(content=metrics_snapshot(engine))


@app.get("/health/bootstrap", dependencies=[Depends(_require_metrics_token)])
def health_bootstrap() -> dict[str, object]:
    return {
        "status": "ok",
        "schema_mode": "alembic_only",
        "alembic_revision": get_current_alembic_revision(),
        "registered_table_count": len(get_registered_table_names()),
        "registered_tables": get_registered_table_names(),
    }


def _run_api() -> None:
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        log_config=UVICORN_LOG_CONFIG,
        access_log=True,
    )


if __name__ == "__main__":
    _run_api()
