"""Structured JSON logging, correlation-id threading and sensitive-field redaction.

This module is the single, stdlib-only home for three operations
concerns:

1. **JSON-structured records** — a :class:`RedactingJsonFormatter`
   emits every log record as a single-line JSON object (timestamp,
   level, logger, correlation id, message). Formatting the message as
   JSON at the *formatter* boundary (rather than calling ``json.dumps``
   at each call site) keeps every existing ``logger.info(...)`` /
   ``logger.exception(...)`` call working unchanged.

2. **Correlation-id threading** — a module-level
   :data:`CORRELATION_CONTEXT` ``ContextVar`` carries the current
   request / task correlation id. The FastAPI request middleware
   (:mod:`src.main`) and the Celery ``task_prerun`` signal
   (:mod:`src.core.celery_app`) set it; the :class:`CorrelationFilter`
   injects it into every emitted record. The outbox ``event_id`` is
   the natural correlation key: a single id links the API dispatch
   log, the publisher's publish log and the worker's execution log.

3. **Sensitive-field redaction** — :func:`redact` scrubs secrets and
   filesystem paths out of log *messages* so operators can share and
   grep logs without leaking material. It is applied by the JSON
   formatter and by a composition that the root handler uses.

Design constraints (ADR / MUST-NOT compliance)
=============================================

- **stdlib only** — no new third-party dependency. Everything is
  ``json`` + ``logging`` + ``contextvars`` + ``re``.
- **pytest / caplog-safe** — :func:`configure_logging` is idempotent
  and installs handlers on the root logger *without mutating foreign
  handlers or lowering an existing level*. ``pytest``'s ``caplog`` attaches its
  own handler and its own message-only formatter, so existing tests
  that assert on ``caplog.text`` (e.g.
  ``test_analyze_session_failure_logs_prompt_and_raw_response``)
  keep passing unchanged: they never consult this module's formatter.
- **does not remove the prompt/LLM-response diagnostics** that the
  analyzer's failure path deliberately logs (a pre-existing,
  test-locked behaviour). :func:`redact` targets *secrets and paths*,
  the genuinely dangerous sensitive data, not arbitrary diagnostic
  text.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
from logging.handlers import WatchedFileHandler

from src.core.config import settings

# ---------------------------------------------------------------------------
# Correlation context
# ---------------------------------------------------------------------------

#: Active correlation id for the current request / Celery task. Set by
#: the FastAPI middleware and the Celery ``task_prerun`` signal; read by
#: :class:`CorrelationFilter`. Uses ``contextvars`` so concurrent async
#: requests and concurrent Celery workers each see their own value.
CORRELATION_CONTEXT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)


def set_correlation_id(value: str | None) -> None:
    """Set the current correlation id for the calling context."""
    CORRELATION_CONTEXT.set(value)


def get_correlation_id() -> str | None:
    """Return the current correlation id (or ``None``)."""
    return CORRELATION_CONTEXT.get()


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

#: JSON-like ``"key": "value"`` pairs whose *value* should always be
#: treated as sensitive (API keys / tokens / passwords / auth headers)
#: regardless of the surrounding text. The quoted value is replaced by
#: ``"***"`` while the key name is preserved.
_SENSITIVE_KEY_PATTERN = re.compile(
    r'("(?:api[_-]?key|apikey|token|secret|password|passwd|authorization)"'
    r'\s*[:=]\s*")([^"]*)(")',
    re.IGNORECASE,
)


def _candidate_secret_values() -> list[str]:
    """Collect the concrete secret values known to this process."""
    values: list[str] = []
    for name in (
        "SECRET_KEY",
        "MEDIA_SIGNING_KEY",
        "PROVIDER_KEY_ENCRYPTION_KEY",
        "MCP_TOKEN",
        "DEFAULT_ADMIN_PASSWORD",
    ):
        value = getattr(settings, name, None)
        if isinstance(value, str) and value:
            values.append(value)
    # DATABASE_URL / REDIS_URL may embed credentials; extract any
    # ``<user>:<password>@`` password component.
    for name in ("DATABASE_URL", "REDIS_URL"):
        value = getattr(settings, name, None)
        if isinstance(value, str) and "@" in value:
            values.append(value)
    return [v for v in values if len(v) >= 8]


def redact(message: str) -> str:
    """Return ``message`` with known secrets and filesystem paths removed.

    Redacts:

    - the configured secret *values* (:data:`Settings.SECRET_KEY` etc.);
    - entire ``DATABASE_URL`` / ``REDIS_URL`` connection strings;
    - ``Authorization``-style headers and any JSON key whose name is an
      obvious secret (``api_key`` / ``password`` / ``token`` …);
    - absolute paths that begin with :data:`Settings.VIDEO_ROOT_PATH` or
      :data:`Settings.PLAYBACK_CACHE_ROOT` (the on-disk video / cache
      trees operators do not want surfaced).

    The function is a no-op on ordinary text; it never alters the
    message shape of a benign diagnostic.
    """
    if not message:
        return message
    scrubbed = message
    for value in _candidate_secret_values():
        if value and value in scrubbed:
            scrubbed = scrubbed.replace(value, "[REDACTED]")
    for root in (settings.VIDEO_ROOT_PATH, settings.PLAYBACK_CACHE_ROOT):
        if root and root in scrubbed:
            scrubbed = _redact_paths(scrubbed, root)
    scrubbed = _SENSITIVE_KEY_PATTERN.sub(r"\1***\3", scrubbed)
    return scrubbed


def _redact_paths(message: str, root: str) -> str:
    """Mask the portion of ``message`` that lies under ``root``.

    Replaces absolute paths whose head is ``root`` (e.g.
    ``/data/videos/2026/09/03/clip.mp4``) with the root followed by a
    single masked marker (``/data/videos/**``) so the log stays readable
    without exposing the on-disk tree.
    """
    escaped = re.escape(root)
    pattern = re.compile(escaped + r"(?:/[^/\s]+)+")
    return pattern.sub(lambda _: root + "/**", message)


# ---------------------------------------------------------------------------
# Filters / formatters
# ---------------------------------------------------------------------------


class CorrelationFilter(logging.Filter):
    """Inject the active correlation id into every emitted record.

    Adds ``record.correlation_id`` (string or ``None``) so the JSON
    formatter can include it without every call site passing it.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = get_correlation_id()  # type: ignore[attr-defined]
        return True


class RedactingJsonFormatter(logging.Formatter):
    """Render a log record as a single-line JSON object.

    The ``message`` field is the redacted, interpolated, human-readable
    message. Structured extra fields (``*args`` keyword ``extra=`` dict)
    are NOT spread into the JSON — we deliberately keep the output flat
    and predictable for machine parsing and log-scanner friendliness.
    Only ``task_id`` and the explicit MCP audit schema are included;
    subclasses can extend :meth:`_extra_fields` for future schemas.
    """

    _MCP_EXTRA_FIELDS = (
        "tool_name",
        "status",
        "source",
        "session_id",
        "user_agent",
        "request",
        "response",
    )

    def _extra_fields(self, record: logging.LogRecord) -> dict[str, object]:
        """Return allow-listed structured fields included in the JSON payload."""
        fields: dict[str, object] = {}
        task_id = getattr(record, "task_id", None)
        if task_id is not None:
            fields["task_id"] = task_id
        for name in self._MCP_EXTRA_FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                fields[name] = redact(value) if isinstance(value, str) else value
        return fields

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        message = redact(message)
        payload: dict[str, object] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "correlation_id": getattr(record, "correlation_id", None),
            "message": message,
        }
        payload.update(self._extra_fields(record))
        return json.dumps(payload, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_SUPPORTED_PROCESS_NAMES = ("api", "worker", "vision-worker", "beat")
_HANDLER_MARKER = "_home_monitor_managed_json_handler"
_CONFIGURED = False
_CONFIGURED_PROCESS_NAME: str | None = None
_CONFIGURED_LOG_DIR: str | None = None


class LoggingConfigurationError(RuntimeError):
    """Raised when the configured per-process log file cannot be initialized."""


def _managed_handlers(root: logging.Logger) -> list[logging.Handler]:
    return [handler for handler in root.handlers if getattr(handler, _HANDLER_MARKER, False)]


def _new_json_handler(handler: logging.Handler) -> logging.Handler:
    handler.setFormatter(RedactingJsonFormatter())
    handler.addFilter(CorrelationFilter())
    setattr(handler, _HANDLER_MARKER, True)
    return handler


def configure_logging(level: int = logging.INFO, *, process_name: str = "api") -> None:
    """Install per-process JSON file and stdout handlers, exactly once.

    ``process_name`` must be ``api``, ``worker``, ``vision-worker`` or
    ``beat``; the file is ``<LOG_DIR>/<process_name>.log``. The directory is
    created eagerly so deployment errors fail at process startup. Both
    handlers use :class:`RedactingJsonFormatter` and
    :class:`CorrelationFilter`; :class:`WatchedFileHandler` reopens a file
    replaced by external log rotation.

    Repeating the same configuration is a no-op. A changed process or
    ``LOG_DIR`` replaces only handlers owned by this module, leaving foreign
    handlers (including pytest's ``caplog``) intact. The root logger level is
    only raised, never lowered below ``level``.
    """
    global _CONFIGURED, _CONFIGURED_LOG_DIR, _CONFIGURED_PROCESS_NAME

    if process_name not in _SUPPORTED_PROCESS_NAMES:
        supported = ", ".join(_SUPPORTED_PROCESS_NAMES)
        raise ValueError(f"Unknown logging process {process_name!r}; expected one of: {supported}")

    root = logging.getLogger()
    log_dir = settings.LOG_DIR
    managed_handlers = _managed_handlers(root)
    if (
        _CONFIGURED
        and _CONFIGURED_PROCESS_NAME == process_name
        and _CONFIGURED_LOG_DIR == log_dir
        and len(managed_handlers) == 2
    ):
        return

    try:
        os.makedirs(log_dir, exist_ok=True)
        file_handler = WatchedFileHandler(
            os.path.join(log_dir, f"{process_name}.log"), encoding="utf-8"
        )
    except OSError as exc:
        raise LoggingConfigurationError(
            f"Unable to initialize file logging for process {process_name!r} "
            f"in LOG_DIR {log_dir!r}: {exc}"
        ) from exc

    stdout_handler = logging.StreamHandler(stream=sys.stdout)
    new_handlers = (_new_json_handler(file_handler), _new_json_handler(stdout_handler))
    for old_handler in managed_handlers:
        root.removeHandler(old_handler)
        old_handler.close()
    for handler in new_handlers:
        root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    _CONFIGURED = True
    _CONFIGURED_PROCESS_NAME = process_name
    _CONFIGURED_LOG_DIR = log_dir


__all__ = [
    "CORRELATION_CONTEXT",
    "CorrelationFilter",
    "LoggingConfigurationError",
    "RedactingJsonFormatter",
    "configure_logging",
    "get_correlation_id",
    "redact",
    "set_correlation_id",
]
