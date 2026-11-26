"""Application composition root.

This module is the **single** place in the codebase allowed to import
``src.infrastructure.*`` adapters for the purpose of binding them to
``src.ports.*`` Protocols. Every concrete
``CeleryTaskDispatcher`` / ``OpenAICompatGatewayFactory`` /
``celery_app.control`` touch-point must be reached through
:func:`bootstrap_production`, which wires the real adapters behind the
composition ``Container``. Use it from ``src.main`` / ``src.tasks`` /
``src.api.mcp`` boot paths.

The hermetic test container (formerly ``bootstrap_for_tests``) and the
locale-provider test seam (formerly ``install_test_locale_provider``)
now live in :mod:`tests.support.bootstrap`; this production module holds
no test doubles or test-only bindings.

Why a dedicated module:

* Use cases (``src/orchestration/...``) depend only on ports, never on
  adapters or Celery objects directly.
* ``src/api``, ``src/api/mcp`` and ``src/tasks`` switch from hard-coded
  ``CeleryTaskDispatcher()`` / ``OpenAICompatGatewayFactory()`` to a
  single ``Container`` injection point.
* Tests build ``Container`` instances without monkeypatching
  ``src.infrastructure`` or any global Celery state.

The composition root also binds the
:class:`~src.orchestration.system_config.LocaleProvider` that
``src.core.i18n.get_system_default_locale`` delegates to, so the i18n
module never touches ``src.db.session`` directly.

Architectural rules (enforced by ``tests/architecture/test_dependency_boundaries.py``):

* Only this module is allowed to ``import src.infrastructure.*``.
* The composition root never owns SQLAlchemy ``Session`` instances or
  stateful gateways — those have request/transaction or per-call
  lifetimes and are constructed by the caller / use case.
* Defaults (``DEFAULT_ADMIN_PASSWORD`` behaviour, empty ``MCP_TOKEN``,
  CORS ``allow_origins``, signed media, UTC storage, provider key
  encryption, FK deletion policy) are **not** touched here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.ports.llm_gateway import LLMGatewayFactoryPort
from src.ports.task_control import HeartbeatReport, TaskControlPort
from src.ports.task_dispatcher import TaskDispatcherPort

if TYPE_CHECKING:
    from src.services.analysis.contracts import AnalysisPorts

# ---------------------------------------------------------------------------
# Container
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Container:
    """The composition root's public surface.

    Every field is a port ``Protocol``-typed binding. Use cases consume
    the container by attribute access; they must never reach into the
    fakes or production adapter modules directly.

    Attributes:
        dispatcher: Async task dispatcher (Celery in production, fake in
            tests). Routes session build / analyzer / summary
            commands into the broker (or in-memory list, under tests).
        llm_factory: LLM gateway factory. ``build(...)`` returns a fresh
            gateway per provider; the factory itself is stateless.
        task_control: Celery ``app.control`` surface — revoke / heartbeat.
            Always present so endpoints can assert broker state without
            importing ``src.core.celery_app`` directly.
    """

    dispatcher: TaskDispatcherPort
    llm_factory: LLMGatewayFactoryPort
    task_control: TaskControlPort


# ---------------------------------------------------------------------------
# Production adapters
# ---------------------------------------------------------------------------


class _CeleryTaskControl(TaskControlPort):
    """Adapter for Celery ``app.control`` revoke / heartbeat.

    This is the only class in ``src.orchestration.*`` allowed to call
    :func:`celery_app.control.revoke` directly. The Celery import is
    deferred to ``__init__`` so that tests that never reach the
    production binding never touch Redis.

    The adapter follows the existing endpoint behaviour:

    * ``revoke(task_id, terminate=...)`` mirrors
      ``celery_app.control.revoke`` and surfaces broker errors as
      ``RuntimeError`` (the endpoint already maps these to HTTP 5001).
    * ``heartbeat(queue)`` uses ``celery_app.control.inspect()`` and
      tolerates ``None`` replies (broker down / no workers); the
      counts come back as ``None`` in that case.
    """

    def __init__(self) -> None:
        # Imported lazily to keep unit tests free of Celery state until
        # they explicitly ask for the production binding.
        from src.core.celery_app import celery_app

        self._celery_app = celery_app

    def revoke(self, task_id: str, *, terminate: bool = False) -> None:
        self._celery_app.control.revoke(task_id, terminate=terminate)

    def heartbeat(self, queue: str = "") -> HeartbeatReport:
        destination = [queue] if queue else None
        try:
            ping = self._celery_app.control.inspect().ping(destination=destination)
        except Exception:
            ping = None

        try:
            active = self._celery_app.control.inspect().active(destination=destination)
        except Exception:
            active = None

        worker_count: int | None = None
        active_count: int | None = None

        if ping:
            worker_count = sum(len(v) for v in ping.values() if isinstance(v, list))
        if active:
            active_count = sum(len(v) for v in active.values() if isinstance(v, list))

        return HeartbeatReport(
            queue=queue,
            worker_count=worker_count,
            active_count=active_count,
        )


# ---------------------------------------------------------------------------
# Public factory: bootstrap_production
# ---------------------------------------------------------------------------


_production_container: Container | None = None


def get_production_container() -> Container:
    """Return the process-wide production container, built once on first use.

    Every entry point (``src.api.deps``, ``src.api.mcp.tools``,
    ``src.orchestration.container_holder``) resolves through this single instance, so the
    process holds exactly one dispatcher / LLM gateway factory / Celery
    control binding rather than one per module.
    """
    global _production_container
    if _production_container is None:
        _production_container = bootstrap_production()
    return _production_container


def bootstrap_production() -> Container:
    """Wire production adapters into a :class:`Container`.

    Importing this function does **not** open a Redis connection or
    create a Celery app — the only I/O happens when use cases actually
    call into the bound ports. The function is safe to invoke from
    application startup; the Celery ``app.control`` adapter is the
    only one that touches a broker at construction time (and only to
    import the module-level ``celery_app``).
    """
    from src.infrastructure.llm.openai_gateway import OpenAICompatGatewayFactory
    from src.infrastructure.tasks.celery_dispatcher import CeleryTaskDispatcher

    _install_production_locale_provider()

    return Container(
        dispatcher=CeleryTaskDispatcher(),
        llm_factory=OpenAICompatGatewayFactory(),
        task_control=_CeleryTaskControl(),
    )


# ---------------------------------------------------------------------------
# Analysis ports bundle (analyzer pipeline)
# ---------------------------------------------------------------------------


def build_analysis_ports_bundle() -> AnalysisPorts:
    """Build the analyzer's :class:`AnalysisPorts` bundle with production bindings.

    The composition root is the only layer allowed to import
    ``src.infrastructure.*``; the frame-set adapter binding
    (``src.infrastructure.frame_sampler.acquire.acquire_frame_set``) is
    supplied here as the explicit ``frame_set`` keyword of
    :func:`src.services.analysis.contracts.build_analysis_ports`, which
    keeps ``src.services`` free of any infrastructure import.

    Both imports are lazy so the composition root's module load-time
    graph does not gain the sampler client or the analysis stages.
    """
    from src.infrastructure.frame_sampler.acquire import acquire_frame_set
    from src.services.analysis.contracts import build_analysis_ports

    return build_analysis_ports(frame_set=acquire_frame_set)


# ---------------------------------------------------------------------------
# Locale provider binding
# ---------------------------------------------------------------------------


def _install_production_locale_provider() -> None:
    """Install the DB-backed :class:`SystemConfigLocaleProvider`.

    Called from :func:`bootstrap_production`. The binding is global
    (module-level state inside ``src.core.i18n``) because the i18n
    helper deliberately has no injected handle to keep its call sites
    simple — the composition root is the only place that flips it from
    the static default to a real DB-backed provider.
    """

    from src.core.i18n import set_locale_provider
    from src.orchestration.system_config import SystemConfigLocaleProvider

    set_locale_provider(SystemConfigLocaleProvider())


__all__ = [
    "Container",
    "bootstrap_production",
    "build_analysis_ports_bundle",
    "get_production_container",
]
