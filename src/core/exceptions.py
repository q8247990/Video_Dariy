"""Compatibility re-export shim for :class:`src.domain.errors.DomainError`.

The canonical definition lives in :mod:`src.domain.errors`; this module keeps the
historical ``src.core.exceptions`` import path working for out-of-tree importers.
It re-exports the *same* class object (not a subclass copy) so ``except`` clauses
and ``app.exception_handlers`` identity checks keep matching.
"""

from src.domain.errors import DomainError

__all__ = ["DomainError"]
