"""Query-layer schema bounds."""

from src.domain.limits import DEFAULT_TOOL_LIMIT, MAX_TOOL_RESULT_LIMIT
from src.orchestration.query.schemas import EventFilters


def test_event_filters_limit_above_cap_is_clamped() -> None:
    assert MAX_TOOL_RESULT_LIMIT == 100
    assert EventFilters(limit=10_000).limit == MAX_TOOL_RESULT_LIMIT


def test_event_filters_limit_below_cap_is_unchanged() -> None:
    assert EventFilters(limit=50).limit == 50
    assert EventFilters().limit == DEFAULT_TOOL_LIMIT
