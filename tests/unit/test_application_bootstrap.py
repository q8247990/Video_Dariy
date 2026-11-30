"""Unit tests for ``src.orchestration.bootstrap`` (composition root).

These tests lock the public surface of the composition root:

* ``bootstrap_production()`` constructs the real adapters but never
  opens a Redis / broker connection at import time — touching its
  methods only fails when a real broker round-trip is needed.
* the production locale provider is installed as part of bootstrapping.

The hermetic ``bootstrap_for_tests`` self-checks were removed together
with the never-collected ``tests/support`` copy; port conformance is
enforced statically by the architecture boundary tests. (The former
``test_fake_*`` block tested the in-repo test doubles themselves rather
than production and was removed in the round-3 audit.)

The tests are deliberately hermetic: no monkeypatching, no test
fixtures that touch Celery / Redis / SQLAlchemy. They prove that the
composition root alone is enough to build a usable container for
application code.
"""

from __future__ import annotations

from src.orchestration.bootstrap import bootstrap_production
from src.ports.task_control import TaskControlPort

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
