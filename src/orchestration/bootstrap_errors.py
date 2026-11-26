"""Bootstrap errors raised by ``src.orchestration.bootstrap``.

Centralised here so that both the production entry point and the test
``bootstrap_for_tests`` override helper (``tests.support.bootstrap``)
share the same exception type without creating an import cycle through
:mod:`src.orchestration.bootstrap`.
"""

from __future__ import annotations


class ConfigurationError(RuntimeError):
    """Raised when the composition root cannot build a valid container.

    Use cases:

    * ``bootstrap_production()`` discovers that a required adapter
      dependency is missing or incompatible (e.g. a stale module that
      no longer satisfies the port's ``Protocol`` shape).
    * ``tests.support.bootstrap.bootstrap_for_tests(...)`` receives an
      override whose value does not satisfy the corresponding port's
      ``Protocol``.
    """

    def __init__(self, message: str, *, binding: str | None = None) -> None:
        super().__init__(message)
        self.binding = binding


__all__ = ["ConfigurationError"]
