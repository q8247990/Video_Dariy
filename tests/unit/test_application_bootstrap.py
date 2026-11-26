"""Unit tests for ``src.orchestration.bootstrap`` (composition root).

These tests lock the public surface of the composition root that every
Wave 1 use case will eventually consume:

* ``bootstrap_production()`` constructs the real adapters but never
  opens a Redis / broker connection at import time — touching its
  methods only fails when a real broker round-trip is needed.
* the in-memory fakes in :mod:`tests.fakes` provide deterministic
  behaviour the rest of the suite relies on.

The hermetic ``bootstrap_for_tests`` coverage now lives in
``tests/support/test_bootstrap_for_tests.py`` (the helper itself moved
out of the production package).

The tests are deliberately hermetic: no monkeypatching, no test
fixtures that touch Celery / Redis / SQLAlchemy. They prove that the
composition root alone is enough to build a usable container for
application code.
"""

from __future__ import annotations

from src.orchestration.bootstrap import bootstrap_production
from src.ports.task_control import HeartbeatReport, TaskControlPort
from tests.fakes.bootstrap_fakes import (
    FakeLLMGatewayFactory,
    FakeTaskControl,
    FakeTaskDispatcher,
)

# ---------------------------------------------------------------------------
# Fakes provide deterministic behaviour
# ---------------------------------------------------------------------------


def test_fake_dispatcher_records_every_command() -> None:
    """The fake dispatcher logs each command type independently."""

    dispatcher = FakeTaskDispatcher()

    build_id = dispatcher.dispatch_session_build(None, _build_session_build_command(source_id=1))
    analyze_id = dispatcher.dispatch_analyze_session(None, _build_analyze_command(session_id=2))
    summary_id = dispatcher.dispatch_generate_daily_summary(
        None, _build_daily_summary_command(target_date_str="2025-01-01")
    )

    assert build_id == "fake-task-1"
    assert analyze_id == "fake-task-2"
    assert summary_id == "fake-task-3"
    assert dispatcher.total_dispatched == 3
    assert dispatcher.dispatched_session_build[0].source_id == 1
    assert dispatcher.dispatched_analyze_session[0].session_id == 2
    assert dispatcher.dispatched_daily_summary[0].target_date_str == "2025-01-01"


def test_fake_dispatcher_supports_scripted_returns() -> None:
    """``set_next_return`` lets tests simulate dedupe / supersession semantics."""

    dispatcher = FakeTaskDispatcher()

    dispatcher.set_next_return(None)
    assert (
        dispatcher.dispatch_session_build(None, _build_session_build_command(source_id=1)) is None
    )

    dispatcher.set_next_return("fixed-id")
    assert (
        dispatcher.dispatch_session_build(None, _build_session_build_command(source_id=2))
        == "fixed-id"
    )
    # Scripted return is single-use — the next call falls back to the counter.
    assert (
        dispatcher.dispatch_session_build(None, _build_session_build_command(source_id=3))
        == "fake-task-1"
    )


def test_fake_task_control_records_revoke_and_heartbeat() -> None:
    """Revoke + heartbeat are recorded without touching Celery."""

    control = FakeTaskControl(default_worker_count=4, default_active_count=1)

    control.revoke("a", terminate=False)
    control.revoke("b", terminate=True)
    report = control.heartbeat(queue="celery")

    assert control.revocations == [("a", False), ("b", True)]
    assert control.heartbeats == ["celery"]
    assert isinstance(report, HeartbeatReport)
    assert report.queue == "celery"
    assert report.worker_count == 4
    assert report.active_count == 1


def test_fake_llm_factory_returns_independent_gateways() -> None:
    """Each ``build()`` call returns a fresh gateway; closures do not leak."""

    factory = FakeLLMGatewayFactory()

    gateway_one = factory.build(
        api_base_url="http://a",
        api_key="k1",
        model_name="m1",
        timeout_seconds=10,
    )
    gateway_two = factory.build(
        api_base_url="http://b",
        api_key="k2",
        model_name="m2",
        timeout_seconds=20,
    )

    assert gateway_one is not gateway_two
    assert gateway_one.model_name == "m1"
    assert gateway_two.model_name == "m2"
    assert factory.build_calls[0]["api_key"] == "k1"
    assert factory.build_calls[1]["api_key"] == "k2"


def test_fake_llm_gateway_records_calls_and_returns_none_by_default() -> None:
    """Default behaviour: ``None`` replies, but calls are recorded."""

    gateway = FakeLLMGatewayFactory().build(
        api_base_url="http://x",
        api_key="k",
        model_name="m",
        timeout_seconds=10,
    )

    text = gateway.chat_completion(messages=[{"role": "user", "content": "hi"}])
    usage = gateway.get_last_usage()

    assert text is None
    assert usage is None
    assert len(gateway.completion_calls) == 1
    assert gateway.completion_calls[0]["messages"][0]["content"] == "hi"


# ---------------------------------------------------------------------------
# bootstrap_production shape (no broker round-trip)
# ---------------------------------------------------------------------------


def test_bootstrap_production_returns_container_with_real_adapters() -> None:
    """Production binding wires the Celery / OpenAI adapters behind the ports."""

    container = bootstrap_production()

    # Concrete classes live under src.infrastructure.* — the composition
    # root is the only place allowed to import them.
    from src.infrastructure.llm.openai_gateway import OpenAICompatGatewayFactory
    from src.infrastructure.tasks.celery_dispatcher import CeleryTaskDispatcher

    assert isinstance(container.dispatcher, CeleryTaskDispatcher)
    assert isinstance(container.llm_factory, OpenAICompatGatewayFactory)
    assert isinstance(container.task_control, TaskControlPort)


def test_bootstrap_production_does_not_require_redis_to_construct() -> None:
    """Constructing the production container does not touch the broker."""

    # If this raises, we have accidentally opened a Redis connection at
    # container construction time. We deliberately avoid calling
    # ``dispatch_*`` or ``control.revoke`` here because those need a
    # real broker; the construction itself must be safe.
    container = bootstrap_production()

    # The container is fresh on every call (no caching by design).
    assert container is not bootstrap_production()


# ---------------------------------------------------------------------------
# Production locale provider binding
# ---------------------------------------------------------------------------


def test_bootstrap_production_installs_db_backed_locale_provider() -> None:
    """``bootstrap_production`` wires ``SystemConfigLocaleProvider`` into core.i18n."""

    from src.core import i18n
    from src.orchestration.system_config import SystemConfigLocaleProvider

    saved = i18n.get_locale_provider()
    try:
        bootstrap_production()
        assert isinstance(i18n.get_locale_provider(), SystemConfigLocaleProvider)
    finally:
        i18n.set_locale_provider(saved)


# ---------------------------------------------------------------------------
# Helpers — command builders
# ---------------------------------------------------------------------------


def _build_session_build_command(source_id: int):
    from src.contracts.commands import SessionBuildCommand

    return SessionBuildCommand(source_id=source_id, scan_mode="hot")


def _build_analyze_command(session_id: int):
    from src.contracts.commands import AnalyzeSessionCommand

    return AnalyzeSessionCommand(session_id=session_id, priority="hot")


def _build_daily_summary_command(target_date_str: str | None):
    from src.contracts.commands import GenerateDailySummaryCommand

    return GenerateDailySummaryCommand(target_date_str=target_date_str)
