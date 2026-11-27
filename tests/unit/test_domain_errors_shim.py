"""Pin the compatibility contracts for the ``DomainError`` shim and ``as_utc`` helper.

Todo 28 keeps a *re-export shim* at ``src.core.exceptions`` (unlike todo 27, which
deleted its shim outright). These assertions freeze the identity of the shim
re-export and the public ``as_utc`` helper. The historical private ``_as_utc``
alias was retired in todo 32: it had no importers outside this test, whose purpose
is the alias assertion itself, so the helper now has a single public name.
"""

from datetime import datetime, timezone

import src.core.exceptions as core_exceptions
import src.domain.errors as domain_errors
from src.core.time_utils import as_utc


def test_core_exceptions_shim_reexports_same_domain_error_class() -> None:
    # Same object, not a re-declared subclass: ``except`` / handler identity holds.
    assert core_exceptions.DomainError is domain_errors.DomainError
    assert domain_errors.DomainError.__module__ == "src.domain.errors"
    assert issubclass(domain_errors.DomainError, ValueError)
    assert core_exceptions.__all__ == ["DomainError"]


def test_as_utc_is_public_single_name() -> None:
    assert as_utc.__module__ == "src.core.time_utils"
    assert not hasattr(__import__("src.core.time_utils", fromlist=["_as_utc"]), "_as_utc")


def test_as_utc_tags_naive_and_preserves_aware() -> None:
    naive = datetime(2026, 11, 27, 10, 30, 0)
    aware = datetime(2026, 11, 27, 10, 30, 0, tzinfo=timezone.utc)

    assert as_utc(naive) == naive.replace(tzinfo=timezone.utc)
    assert as_utc(aware) is aware
