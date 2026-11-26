"""Query-layer schema bounds."""

from src.orchestration.query.schemas import MAX_EVENT_FILTER_LIMIT, EventFilters


def test_event_filters_limit_above_cap_is_clamped() -> None:
    assert EventFilters(limit=10_000).limit == MAX_EVENT_FILTER_LIMIT


def test_event_filters_limit_below_cap_is_unchanged() -> None:
    assert EventFilters(limit=50).limit == 50
    assert EventFilters().limit == 20
