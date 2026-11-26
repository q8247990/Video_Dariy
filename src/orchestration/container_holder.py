"""Process-local holders for the composition-root singletons.

The API, the MCP server and the Celery task layer all need the same
wired ports (dispatcher, LLM gateway factory, task control) plus the
analyzer's :class:`~src.services.analysis.contracts.AnalysisPorts`
bundle. Keeping one holder module here means those entry points cannot
drift apart, and tests have a single place to substitute fakes.

Both holders are **lazy**: nothing is built at import time. The
production container (and the production analysis-ports bundle) is
constructed on first :func:`get_container` / :func:`get_analysis_ports`
access, so importing this module never triggers the composition root.

Production code calls :func:`get_container` / :func:`get_analysis_ports`;
tests call :func:`set_container_for_tests` /
:func:`set_analysis_ports_for_tests` and restore with
:func:`reset_container_for_tests` / :func:`reset_analysis_ports_for_tests`
(which drop the reference so the next access rebuilds the production
binding).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.orchestration.bootstrap import Container, get_production_container

if TYPE_CHECKING:
    from src.services.analysis.contracts import AnalysisPorts

_container: Container | None = None

_analysis_ports: AnalysisPorts | None = None


def get_container() -> Container:
    global _container
    if _container is None:
        _container = get_production_container()
    return _container


def set_container_for_tests(container: Container) -> None:
    global _container
    _container = container


def reset_container_for_tests() -> None:
    global _container
    _container = None


def get_analysis_ports() -> AnalysisPorts:
    """Return the analyzer's production :class:`AnalysisPorts` bundle.

    Built through :func:`src.orchestration.bootstrap.build_analysis_ports_bundle`
    on first access, so importing this module does not pull in the frame
    sampler client or the analysis stages.
    """
    global _analysis_ports
    if _analysis_ports is None:
        from src.orchestration.bootstrap import build_analysis_ports_bundle

        _analysis_ports = build_analysis_ports_bundle()
    return _analysis_ports


def set_analysis_ports_for_tests(ports: AnalysisPorts) -> None:
    global _analysis_ports
    _analysis_ports = ports


def reset_analysis_ports_for_tests() -> None:
    global _analysis_ports
    _analysis_ports = None


__all__ = [
    "get_analysis_ports",
    "get_container",
    "reset_analysis_ports_for_tests",
    "reset_container_for_tests",
    "set_analysis_ports_for_tests",
    "set_container_for_tests",
]
