"""Unit test for the event_id -> worker-log correlation wiring.

The outbox publisher sends every Celery message with
``task_id = OutboxEvent.event_id`` (ADR §7), and
:mod:`src.core.celery_app` registers a ``task_prerun`` signal that copies
``self.request.id`` into the correlation ContextVar. This test fires that
signal to prove the worker-side chain: a single ``event_id`` becomes the
``correlation_id`` on the task's structured log lines, matching the same
id the API dispatch log and the publisher log already carry.

Importing :mod:`src.core.celery_app` triggers the signal-registration
side effect at module load time (see :func:`_wire_correlation_signals`),
so the tests do not need to reach into the private helper — they fire
the registered ``task_prerun`` / ``task_postrun`` signals directly and
assert on the public :func:`get_correlation_id` boundary.
"""

from __future__ import annotations

import pytest
from celery.signals import setup_logging, task_postrun, task_prerun

from src.core import celery_app
from src.core.logging_config import (
    CORRELATION_CONTEXT,
    get_correlation_id,
    set_correlation_id,
)


def test_task_prerun_signal_sets_correlation_from_task_id() -> None:
    set_correlation_id(None)
    task_prerun.send(sender=None, task_id="evt-abc-123")
    try:
        assert get_correlation_id() == "evt-abc-123"
    finally:
        task_postrun.send(sender=None)
        assert get_correlation_id() is None


def test_task_prerun_with_empty_task_id_leaves_correlation_none() -> None:
    set_correlation_id(None)
    task_prerun.send(sender=None, task_id="")
    assert get_correlation_id() is None
    task_postrun.send(sender=None)
    assert CORRELATION_CONTEXT.get() is None


@pytest.mark.parametrize("process_name", ("worker", "vision-worker", "beat"))
def test_setup_logging_signal_uses_process_environment(
    monkeypatch: pytest.MonkeyPatch, process_name: str
) -> None:
    configured: list[str] = []
    monkeypatch.setenv("LOGGING_PROCESS", process_name)
    monkeypatch.setattr(
        celery_app,
        "configure_logging",
        lambda **kwargs: configured.append(kwargs["process_name"]),
    )

    setup_logging.send(
        sender=None,
        loglevel=20,
        logfile=None,
        format=None,
        colorize=False,
    )

    assert configured == [process_name]
    assert celery_app.celery_app.conf.worker_hijack_root_logger is False
