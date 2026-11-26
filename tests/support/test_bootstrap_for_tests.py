"""Unit tests for the hermetic test composition root (``tests.support.bootstrap``).

These lock the public surface of :func:`bootstrap_for_tests`, which used to
live in the production module ``src/orchestration/bootstrap.py``:

* ``bootstrap_for_tests()`` returns a ``Container`` populated with fakes
  by default, so unit tests can build hermetic use cases without
  monkeypatching anything under ``src.infrastructure``.
* Every binding is overridable through a keyword argument; overrides
  that do not satisfy the corresponding port raise
  :class:`ConfigurationError` with the offending binding name.
* It installs the in-memory :class:`StaticLocaleProvider`.

The tests are deliberately hermetic: no monkeypatching, no test fixtures
that touch Celery / Redis / SQLAlchemy.
"""

from __future__ import annotations

import pytest

from src.orchestration.bootstrap import Container
from src.orchestration.bootstrap_errors import ConfigurationError
from src.ports.llm_gateway import LLMGatewayFactoryPort
from src.ports.task_control import TaskControlPort
from src.ports.task_dispatcher import TaskDispatcherPort
from tests.fakes.bootstrap_fakes import (
    FakeLLMGatewayFactory,
    FakeTaskControl,
    FakeTaskDispatcher,
)
from tests.support.bootstrap import bootstrap_for_tests

# ---------------------------------------------------------------------------
# bootstrap_for_tests default behaviour
# ---------------------------------------------------------------------------


def test_bootstrap_for_tests_returns_container_with_all_fakes() -> None:
    """Default bindings come from ``tests.fakes``; every port is populated."""

    container = bootstrap_for_tests()

    assert isinstance(container, Container)
    assert isinstance(container.dispatcher, FakeTaskDispatcher)
    assert isinstance(container.llm_factory, FakeLLMGatewayFactory)
    assert isinstance(container.task_control, FakeTaskControl)


def test_bootstrap_for_tests_ports_satisfy_protocols() -> None:
    """Every binding must be a runtime-checkable Protocol instance."""

    container = bootstrap_for_tests()

    assert isinstance(container.dispatcher, TaskDispatcherPort)
    assert isinstance(container.llm_factory, LLMGatewayFactoryPort)
    assert isinstance(container.task_control, TaskControlPort)


def test_bootstrap_for_tests_returns_fresh_containers_each_call() -> None:
    """Each call yields a brand-new container; no shared mutable state."""

    first = bootstrap_for_tests()
    second = bootstrap_for_tests()

    assert first is not second
    assert first.dispatcher is not second.dispatcher
    assert first.task_control is not second.task_control


# ---------------------------------------------------------------------------
# bootstrap_for_tests overrides
# ---------------------------------------------------------------------------


def test_bootstrap_for_tests_accepts_dispatcher_override() -> None:
    """Custom dispatcher flows through to the Container unchanged."""

    custom = FakeTaskDispatcher(task_id_prefix="custom")

    container = bootstrap_for_tests(dispatcher=custom)

    assert container.dispatcher is custom
    # Smoke: the custom prefix must survive a real call so the binding
    # is wired through, not copied.
    task_id = container.dispatcher.dispatch_session_build(
        None,
        _build_session_build_command(source_id=1),
    )
    assert task_id == "custom-1"
    assert custom.dispatched_session_build[-1].source_id == 1


def test_bootstrap_for_tests_accepts_task_control_override() -> None:
    """Custom task control flows through and records revoke / heartbeat."""

    custom = FakeTaskControl(default_worker_count=3, default_active_count=2)

    container = bootstrap_for_tests(task_control=custom)

    assert container.task_control is custom
    container.task_control.revoke("task-xyz", terminate=True)
    assert custom.revocations == [("task-xyz", True)]


def test_bootstrap_for_tests_accepts_llm_factory_override() -> None:
    """Custom LLM factory flows through and returns fake gateways on build()."""

    custom = FakeLLMGatewayFactory()

    container = bootstrap_for_tests(llm_factory=custom)

    assert container.llm_factory is custom
    gateway = container.llm_factory.build(
        api_base_url="http://localhost",
        api_key="key",
        model_name="m",
        timeout_seconds=30,
    )
    assert gateway.model_name == "m"
    assert custom.gateways[-1] == gateway


def test_bootstrap_for_tests_accepts_full_override() -> None:
    """All three bindings can be overridden simultaneously."""

    custom_dispatcher = FakeTaskDispatcher(task_id_prefix="all")
    custom_factory = FakeLLMGatewayFactory()
    custom_task_control = FakeTaskControl()

    container = bootstrap_for_tests(
        dispatcher=custom_dispatcher,
        llm_factory=custom_factory,
        task_control=custom_task_control,
    )

    assert container.dispatcher is custom_dispatcher
    assert container.llm_factory is custom_factory
    assert container.task_control is custom_task_control


# ---------------------------------------------------------------------------
# bootstrap_for_tests validation
# ---------------------------------------------------------------------------


def test_bootstrap_for_tests_rejects_wrong_type_for_dispatcher() -> None:
    """Passing a non-dispatcher object raises ConfigurationError with binding name."""

    class NotADispatcher:
        pass

    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap_for_tests(dispatcher=NotADispatcher())  # type: ignore[arg-type]

    assert exc_info.value.binding == "dispatcher"
    assert "TaskDispatcherPort" in str(exc_info.value)


def test_bootstrap_for_tests_rejects_wrong_type_for_task_control() -> None:
    """Task control binding is also validated."""

    class NotATaskControl:
        pass

    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap_for_tests(task_control=NotATaskControl())  # type: ignore[arg-type]

    assert exc_info.value.binding == "task_control"


def test_bootstrap_for_tests_rejects_wrong_type_for_llm_factory() -> None:
    """LLM factory binding is also validated."""

    class NotAFactory:
        pass

    with pytest.raises(ConfigurationError) as exc_info:
        bootstrap_for_tests(llm_factory=NotAFactory())  # type: ignore[arg-type]

    assert exc_info.value.binding == "llm_factory"


# ---------------------------------------------------------------------------
# Locale provider binding
# ---------------------------------------------------------------------------


def test_bootstrap_for_tests_installs_static_locale_provider() -> None:
    """``bootstrap_for_tests`` swaps the i18n provider for an in-memory default."""

    from src.core import i18n
    from src.orchestration.system_config import StaticLocaleProvider

    saved = i18n.get_locale_provider()
    try:
        bootstrap_for_tests()
        assert isinstance(i18n.get_locale_provider(), StaticLocaleProvider)
        # The installed provider must still expose the default locale.
        assert i18n.get_system_default_locale() == "zh-CN"
    finally:
        i18n.set_locale_provider(saved)


# ---------------------------------------------------------------------------
# Helpers — command builders
# ---------------------------------------------------------------------------


def _build_session_build_command(source_id: int):
    from src.contracts.commands import SessionBuildCommand

    return SessionBuildCommand(source_id=source_id, scan_mode="hot")
