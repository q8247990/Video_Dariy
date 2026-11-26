"""Test-only support helpers (hermetic composition root, etc.).

Re-exports the stable surface so tests can write
``from tests.support import bootstrap_for_tests``.
"""

from __future__ import annotations

from tests.support.bootstrap import bootstrap_for_tests, install_test_locale_provider

__all__ = ["bootstrap_for_tests", "install_test_locale_provider"]
