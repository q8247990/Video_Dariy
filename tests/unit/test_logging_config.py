"""Unit tests for structured JSON logging, correlation ids and redaction.

These tests pin the behaviour of :mod:`src.core.logging_config` without
touching the live process logger (so they never interfere with other
tests or ``caplog``). They cover:

- :func:`redact` scrubbing known secret values and video/cache paths.
- :class:`RedactingJsonFormatter` emitting a single-line JSON record
  whose ``message`` is redacted and whose ``correlation_id`` reflects
  the active :data:`CORRELATION_CONTEXT`.
- :class:`CorrelationFilter` injecting the active correlation id.
- :func:`configure_logging` being idempotent.
- JSON-formatted logs containing known secrets / paths show no hits.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from logging.handlers import WatchedFileHandler
from pathlib import Path
from unittest.mock import Mock

import pytest

from src import main as main_module
from src.core import logging_config
from src.core.config import Settings, settings
from src.core.logging_config import (
    CorrelationFilter,
    LoggingConfigurationError,
    RedactingJsonFormatter,
    configure_logging,
    redact,
    set_correlation_id,
)


@pytest.fixture(autouse=True)
def _preserve_root_logging() -> Iterator[None]:
    root = logging.getLogger()
    original_level = root.level
    original_managed = logging_config._managed_handlers(root)
    original_state = (
        logging_config._CONFIGURED,
        logging_config._CONFIGURED_PROCESS_NAME,
        logging_config._CONFIGURED_LOG_DIR,
    )
    for handler in original_managed:
        root.removeHandler(handler)
    try:
        yield
    finally:
        for handler in logging_config._managed_handlers(root):
            root.removeHandler(handler)
            handler.close()
        for handler in original_managed:
            root.addHandler(handler)
        root.setLevel(original_level)
        (
            logging_config._CONFIGURED,
            logging_config._CONFIGURED_PROCESS_NAME,
            logging_config._CONFIGURED_LOG_DIR,
        ) = original_state


def test_log_dir_default() -> None:
    assert Settings.model_fields["LOG_DIR"].default == "/data/logs"


def test_log_dir_reads_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    assert Settings(_env_file=None).LOG_DIR == str(tmp_path)


def test_uvicorn_inherits_managed_root_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    config = main_module.UVICORN_LOG_CONFIG
    assert config["disable_existing_loggers"] is False
    assert "handlers" not in config
    assert "formatters" not in config
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        logger_config = config["loggers"][logger_name]
        assert logger_config["handlers"] == []
        assert logger_config["propagate"] is True

    run = Mock()
    monkeypatch.setattr(main_module.uvicorn, "run", run)
    main_module._run_api()

    assert run.call_args.kwargs["log_config"] is config
    assert run.call_args.kwargs["access_log"] is True


# ---------------------------------------------------------------------------
# redact()
# ---------------------------------------------------------------------------


def test_redact_scrubs_secret_values() -> None:
    secret = settings.SECRET_KEY
    result = redact(f"request failed with key={secret} and extra noise")
    assert secret not in result
    assert "[REDACTED]" in result


def test_redact_scrubs_database_url() -> None:
    url = settings.DATABASE_URL
    assert "@" in url  # sanity: the configured URL embeds credentials
    result = redact(f"connecting to {url}")
    assert url not in result


def test_redact_scrubs_video_root_path() -> None:
    root = settings.VIDEO_ROOT_PATH
    path = f"{root}/2026/09/03/clip.mp4"
    result = redact(f"processing {path} now")
    assert path not in result
    assert f"{root}/**" in result


def test_redact_scrubs_sensitive_json_key() -> None:
    msg = '{"model": "x", "api_key": "sk-abcdef123456", "prompt": "hi"}'
    result = redact(msg)
    assert "sk-abcdef123456" not in result
    assert "prompt" in result  # benign keys are left intact


def test_redact_is_noop_on_benign_text() -> None:
    msg = "heartbeat completed normally: dispatched_hot=0"
    assert redact(msg) == msg


# ---------------------------------------------------------------------------
# Formatter / filter
# ---------------------------------------------------------------------------


def _emit_through(record_message: str, *, task_id: str | None = None) -> dict:
    formatter = RedactingJsonFormatter()
    filter_ = CorrelationFilter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg=record_message,
        args=(),
        exc_info=None,
    )
    if task_id is not None:
        record.task_id = task_id  # type: ignore[attr-defined]
    assert filter_.filter(record)
    payload = json.loads(formatter.format(record))
    return payload


def test_formatter_emits_single_line_json_with_correlation() -> None:
    set_correlation_id("corr-123")
    try:
        payload = _emit_through("analysis finished session=42")
    finally:
        set_correlation_id(None)
    assert payload["message"] == "analysis finished session=42"
    assert payload["correlation_id"] == "corr-123"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "test.logger"
    assert "timestamp" in payload
    assert {
        "timestamp",
        "level",
        "logger",
        "correlation_id",
        "message",
    } <= payload.keys()
    assert "task_id" not in payload


def test_formatter_includes_task_id_when_present() -> None:
    payload = _emit_through("worker started", task_id="celery-task-42")
    assert payload["task_id"] == "celery-task-42"


def test_formatter_redacts_secret_in_message() -> None:
    secret = settings.SECRET_KEY
    payload = _emit_through(f"failed: token={secret}")
    assert secret not in payload["message"]
    assert "[REDACTED]" in payload["message"]


def test_correlation_filter_defaults_to_none_when_unset() -> None:
    set_correlation_id(None)
    payload = _emit_through("no correlation")
    assert payload["correlation_id"] is None


# ---------------------------------------------------------------------------
# configure_logging()
# ---------------------------------------------------------------------------


def test_configure_logging_is_idempotent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "LOG_DIR", str(tmp_path))
    configure_logging()
    root = logging.getLogger()
    pre_handlers = list(root.handlers)
    assert len(logging_config._managed_handlers(root)) == 2
    assert (tmp_path / "api.log").exists()

    configure_logging()

    assert root.handlers == pre_handlers
    assert len(logging_config._managed_handlers(root)) == 2


@pytest.mark.parametrize("process_name", ("api", "worker", "vision-worker", "beat"))
def test_configure_logging_creates_named_process_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, process_name: str
) -> None:
    log_dir = tmp_path / "nested" / "logs"
    monkeypatch.setattr(settings, "LOG_DIR", str(log_dir))

    configure_logging(process_name=process_name)
    logging.getLogger(f"test.process.{process_name}").info("process ready")
    for handler in logging_config._managed_handlers(logging.getLogger()):
        handler.flush()

    log_file = log_dir / f"{process_name}.log"
    assert log_file.is_file()
    payload = json.loads(log_file.read_text(encoding="utf-8").splitlines()[-1])
    assert payload["logger"] == f"test.process.{process_name}"
    assert payload["message"] == "process ready"


def test_file_and_stdout_handlers_emit_redacted_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "LOG_DIR", str(tmp_path))
    configure_logging(process_name="api")
    set_correlation_id("corr-file-123")
    try:
        logging.getLogger("test.file.and.stdout").info(
            "request failed with key=%s", settings.SECRET_KEY, extra={"task_id": "task-file-123"}
        )
    finally:
        set_correlation_id(None)

    managed = logging_config._managed_handlers(logging.getLogger())
    for handler in managed:
        handler.flush()
    file_payload = json.loads((tmp_path / "api.log").read_text(encoding="utf-8").strip())
    stdout_payloads = [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    assert len(stdout_payloads) == 1
    required_keys = {"timestamp", "level", "logger", "correlation_id", "message"}
    for payload in (file_payload, stdout_payloads[0]):
        assert required_keys <= payload.keys()
        assert payload["correlation_id"] == "corr-file-123"
        assert payload["task_id"] == "task-file-123"
        assert settings.SECRET_KEY not in payload["message"]
        assert "[REDACTED]" in payload["message"]

    assert sum(isinstance(handler, WatchedFileHandler) for handler in managed) == 1
    stdout_handlers = [
        handler
        for handler in managed
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, WatchedFileHandler)
    ]
    assert len(stdout_handlers) == 1
    assert stdout_handlers[0].stream is sys.stdout
    assert all(isinstance(handler.formatter, RedactingJsonFormatter) for handler in managed)
    assert all(
        any(isinstance(filter_, CorrelationFilter) for filter_ in handler.filters)
        for handler in managed
    )


def test_changed_process_replaces_managed_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "LOG_DIR", str(tmp_path))
    configure_logging(process_name="api")
    root = logging.getLogger()
    original_handlers = logging_config._managed_handlers(root)

    configure_logging(process_name="worker")

    current_handlers = logging_config._managed_handlers(root)
    assert len(current_handlers) == 2
    assert all(handler not in root.handlers for handler in original_handlers)
    assert (tmp_path / "api.log").is_file()
    assert (tmp_path / "worker.log").is_file()


def test_unknown_process_name_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown logging process 'unknown'"):
        configure_logging(process_name="unknown")


def test_unusable_log_dir_raises_clear_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blocked_path = tmp_path / "not-a-directory"
    blocked_path.write_text("blocks directory creation", encoding="utf-8")
    monkeypatch.setattr(settings, "LOG_DIR", str(blocked_path))

    with pytest.raises(LoggingConfigurationError) as exc_info:
        configure_logging(process_name="api")

    message = str(exc_info.value)
    assert "Unable to initialize file logging for process 'api'" in message
    assert f"LOG_DIR '{blocked_path}'" in message
    assert isinstance(exc_info.value.__cause__, OSError)
    assert logging_config._managed_handlers(logging.getLogger()) == []


# ---------------------------------------------------------------------------
# Sensitive-field acceptance: formatted logs show no known secrets/paths.
# ---------------------------------------------------------------------------


def test_structured_logs_show_no_known_secrets_or_paths() -> None:
    secret = settings.SECRET_KEY
    media = settings.MEDIA_SIGNING_KEY
    provider_key = settings.PROVIDER_KEY_ENCRYPTION_KEY
    video_path = f"{settings.VIDEO_ROOT_PATH}/nested/cam/rec.mp4"
    sample = (
        "request handler: db_url=%(db_url)s key=%(secret)s media=%(media)s "
        "provider=%(provider)s path=%(path)s"
    ) % {
        "db_url": settings.DATABASE_URL,
        "secret": secret,
        "media": media,
        "provider": provider_key,
        "path": video_path,
    }
    payload = _emit_through(sample)
    emitted = payload["message"]
    for marker in (secret, media, provider_key, settings.DATABASE_URL, video_path):
        assert marker not in emitted, f"leaked sensitive value: {marker!r}"
