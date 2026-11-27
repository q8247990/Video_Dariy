"""Shared pagination and tool-result limits.

This module is a domain leaf: keep it free of imports from other ``src``
modules so every transport and orchestration layer can share these bounds.
"""

DEFAULT_PAGE_SIZE: int = 20
MAX_PAGE_SIZE: int = 100
DEFAULT_TOOL_LIMIT: int = 20
MAX_TOOL_RESULT_LIMIT: int = 100


def clamp_limit(
    value: int,
    *,
    maximum: int = MAX_TOOL_RESULT_LIMIT,
    minimum: int = 1,
) -> int:
    """Coerce ``value`` to int and clamp it to the inclusive requested bounds."""
    return max(minimum, min(int(value), maximum))
