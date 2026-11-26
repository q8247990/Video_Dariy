"""Hermetic composition-root helpers for tests.

These helpers used to live in the production composition root
(``src/orchestration/bootstrap.py``). They are test-only seams, so they now
live under ``tests/support/``:

* :func:`bootstrap_for_tests` — builds a :class:`~src.orchestration.bootstrap.Container`
  whose default bindings are the in-memory fakes from :mod:`tests.fakes`.
  Every binding accepts an explicit override; an override that does not
  satisfy the corresponding port ``Protocol`` raises
  :class:`~src.orchestration.bootstrap_errors.ConfigurationError` so test
  setup failures surface clearly instead of producing a runtime
  ``AttributeError`` later.
* :func:`install_test_locale_provider` — installs a deterministic
  :class:`~src.orchestration.system_config.StaticLocaleProvider` (or a
  caller-supplied provider) so tests never hit the DB-backed locale
  provider.

The production package never imports anything from this module (guarded by
``tests/architecture/test_dependency_boundaries.py``).
"""

from __future__ import annotations

from typing import Any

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

__all__ = ["bootstrap_for_tests", "install_test_locale_provider"]


def bootstrap_for_tests(
    *,
    dispatcher: TaskDispatcherPort | None = None,
    llm_factory: LLMGatewayFactoryPort | None = None,
    task_control: TaskControlPort | None = None,
) -> Container:
    """Build a hermetic :class:`Container` for tests.

    Every binding accepts an explicit override; missing bindings fall
    back to the corresponding fake from :mod:`tests.fakes.bootstrap_fakes`.
    Any override that does not satisfy the corresponding port ``Protocol``
    raises :class:`ConfigurationError` so test setup failures surface
    clearly instead of producing a runtime ``AttributeError`` later.
    """

    resolved_dispatcher: TaskDispatcherPort = dispatcher or FakeTaskDispatcher()
    _verify_port(resolved_dispatcher, TaskDispatcherPort, binding="dispatcher")

    resolved_llm_factory: LLMGatewayFactoryPort = llm_factory or FakeLLMGatewayFactory()
    _verify_port(resolved_llm_factory, LLMGatewayFactoryPort, binding="llm_factory")

    resolved_task_control: TaskControlPort = task_control or FakeTaskControl()
    _verify_port(resolved_task_control, TaskControlPort, binding="task_control")

    install_test_locale_provider()

    return Container(
        dispatcher=resolved_dispatcher,
        llm_factory=resolved_llm_factory,
        task_control=resolved_task_control,
    )


def install_test_locale_provider(provider: Any = None) -> None:
    """Install a :class:`LocaleProvider` for tests / callers.

    Tests that need a deterministic default locale call this with a
    :class:`~src.orchestration.system_config.StaticLocaleProvider` (or
    leave ``provider=None`` to install one that returns
    :data:`src.core.i18n.DEFAULT_LOCALE`).

    Type is written as ``Any`` to avoid importing the Protocol class at
    module scope — that keeps the module's import graph light.
    """

    from src.core.i18n import set_locale_provider
    from src.orchestration.system_config import StaticLocaleProvider

    set_locale_provider(provider if provider is not None else StaticLocaleProvider())


def _verify_port(instance: Any, port: type, *, binding: str) -> None:
    """Defensive runtime check that ``instance`` satisfies ``port``.

    The ``Protocol`` classes are decorated with ``@runtime_checkable``
    so ``isinstance`` is meaningful. We use this purely as a guardrail
    against accidentally feeding an unbound mock into the test container;
    static type checking still does the heavy lifting.
    """

    if not isinstance(instance, port):
        raise ConfigurationError(
            (
                f"Composition binding {binding!r} expected an instance of "
                f"{port.__name__}; got {type(instance).__name__}"
            ),
            binding=binding,
        )
