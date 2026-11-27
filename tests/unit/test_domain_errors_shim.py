"""Pin the compatibility contracts for the ``DomainError`` shim and ``as_utc`` alias.

Todo 28 keeps a *re-export shim* at ``src.core.exceptions`` (unlike todo 27, which
deleted its shim outright). These assertions freeze both the identity of the shim
re-export and the historical ``_as_utc`` alias so neither can drift into a
divergent copy later.
"""

from datetime import datetime, timezone

import src.core.exceptions as core_exceptions
import src.domain.errors as domain_errors
from src.core.time_utils import _as_utc, as_utc


def test_core_exceptions_shim_reexports_same_domain_error_class() -> None:
    # Same object, not a re-declared subclass: ``except`` / handler identity holds.
    assert core_exceptions.DomainError is domain_errors.DomainError
    assert domain_errors.DomainError.__module__ == "src.domain.errors"
    assert issubclass(domain_errors.DomainError, ValueError)
    assert core_exceptions.__all__ == ["DomainError"]


def test_as_utc_is_public_and_old_private_name_is_same_function() -> None:
    assert as_utc.__module__ == "src.core.time_utils"
    assert _as_utc is as_utc


def test_as_utc_tags_naive_and_preserves_aware() -> None:
    naive = datetime(2026, 11, 27, 10, 30, 0)
    aware = datetime(2026, 11, 27, 10, 30, 0, tzinfo=timezone.utc)

    assert as_utc(naive) == naive.replace(tzinfo=timezone.utc)
    assert as_utc(aware) is aware
