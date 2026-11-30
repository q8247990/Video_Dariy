"""Tests for ``src.orchestration.system_config`` locale providers.

These tests lock the boundary contract enforced by the architecture
boundary test (Todo 8): ``src/core/i18n`` does **not** import
``src.db.session``; instead it delegates the system-default locale
lookup to a ``LocaleProvider`` Protocol. This module exercises both
the production-shaped DB-backed provider and the in-memory fakes used
by tests.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from src.core.i18n import (
    DEFAULT_LOCALE,
    get_locale_provider,
    get_system_default_locale,
    reset_locale_provider,
    set_locale_provider,
)
from src.orchestration.system_config import (
    CallableLocaleProvider,
    StaticLocaleProvider,
    SystemConfigLocaleProvider,
)


def test_static_locale_provider_invalidate_is_noop() -> None:
    provider = StaticLocaleProvider("en-US")
    provider.invalidate()
    assert provider.get_default_locale() == "en-US"


# ---------------------------------------------------------------------------
# CallableLocaleProvider
# ---------------------------------------------------------------------------


def test_callable_locale_provider_invokes_loader_each_time() -> None:
    calls: list[int] = []

    def _loader() -> str:
        calls.append(1)
        return "zh-CN"

    provider = CallableLocaleProvider(_loader)
    assert provider.get_default_locale() == "zh-CN"
    assert provider.get_default_locale() == "zh-CN"
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# SystemConfigLocaleProvider — DB error / fallback behaviour
# ---------------------------------------------------------------------------


def test_system_config_locale_provider_returns_default_when_session_unavailable() -> None:
    """If the session factory raises (e.g. session cannot be opened), default is returned."""

    factory = MagicMock(side_effect=RuntimeError("db down"))
    provider = SystemConfigLocaleProvider(session_factory=factory)
    assert provider.get_default_locale() == DEFAULT_LOCALE


def test_system_config_locale_provider_returns_default_on_query_error() -> None:
    """DB driver errors must not bubble; the legacy contract swallows them."""

    fake_session = MagicMock()
    fake_session.query.return_value.filter.return_value.first.side_effect = RuntimeError("db down")
    factory = MagicMock(return_value=fake_session)

    provider = SystemConfigLocaleProvider(session_factory=factory)
    assert provider.get_default_locale() == DEFAULT_LOCALE


def test_system_config_locale_provider_returns_default_when_row_missing() -> None:
    """No row in ``system_config`` → DEFAULT_LOCALE."""

    fake_session = MagicMock()
    fake_session.query.return_value.filter.return_value.first.return_value = None
    factory = MagicMock(return_value=fake_session)

    provider = SystemConfigLocaleProvider(session_factory=factory)
    assert provider.get_default_locale() == DEFAULT_LOCALE


def test_system_config_locale_provider_caches_value() -> None:
    """Subsequent calls within the TTL window return the cached value."""

    fake_session = MagicMock()
    row = MagicMock()
    row.config_value = "en-US"
    fake_session.query.return_value.filter.return_value.first.return_value = row
    factory = MagicMock(return_value=fake_session)

    provider = SystemConfigLocaleProvider(ttl_seconds=60.0, session_factory=factory)
    assert provider.get_default_locale() == "en-US"
    # Second call must not re-open the session.
    assert provider.get_default_locale() == "en-US"
    assert factory.call_count == 1


def test_system_config_locale_provider_invalidate_clears_cache() -> None:
    """After ``invalidate``, the next call re-reads the DB."""

    fake_session = MagicMock()
    row = MagicMock()
    row.config_value = "en-US"
    fake_session.query.return_value.filter.return_value.first.return_value = row
    factory = MagicMock(return_value=fake_session)

    provider = SystemConfigLocaleProvider(ttl_seconds=60.0, session_factory=factory)
    provider.get_default_locale()
    provider.invalidate()
    provider.get_default_locale()
    assert factory.call_count == 2


# ---------------------------------------------------------------------------
# src.core.i18n integration — composition-root swap
# ---------------------------------------------------------------------------


def test_core_i18n_uses_active_provider() -> None:
    """``get_system_default_locale`` delegates to the bound provider."""

    saved = get_locale_provider()
    try:
        set_locale_provider(StaticLocaleProvider("en-US"))
        assert get_system_default_locale() == "en-US"
        set_locale_provider(StaticLocaleProvider("zh-CN"))
        assert get_system_default_locale() == "zh-CN"
    finally:
        set_locale_provider(saved)


def test_core_i18n_default_provider_returns_default_locale() -> None:
    """Without explicit binding, the static default kicks in."""

    saved = get_locale_provider()
    try:
        reset_locale_provider()
        assert get_system_default_locale() == DEFAULT_LOCALE
    finally:
        set_locale_provider(saved)
