"""Test doubles for the ``src.ports`` seams.

Exports every fake from :mod:`tests.fakes.bootstrap_fakes` so tests can use
``from tests.fakes import FakeTaskDispatcher``. This package is test-only:
production ``src/**`` must never import ``tests.*`` (guarded by
``tests/architecture/test_dependency_boundaries.py``).
"""

from __future__ import annotations

from tests.fakes.bootstrap_fakes import (
    FakeAnalysisPorts,
    FakeLLMGateway,
    FakeLLMGatewayFactory,
    FakeTaskControl,
    FakeTaskDispatcher,
    ScriptedVisionGateway,
    ScriptedVisionGatewayFactory,
)

__all__ = [
    "FakeAnalysisPorts",
    "FakeLLMGateway",
    "FakeLLMGatewayFactory",
    "FakeTaskControl",
    "FakeTaskDispatcher",
    "ScriptedVisionGateway",
    "ScriptedVisionGatewayFactory",
]
