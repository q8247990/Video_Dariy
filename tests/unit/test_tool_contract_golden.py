"""Contract goldens for the shared tool core (MCP + QA single source of truth).

MCP and QA are protocol wrappers over ONE execution core and ONE tool
metadata table. These tests lock, against the approved target state:

* MCP ``tools/list`` JSON structure (``name``/``description``/
  ``inputSchema``/``required``/``additionalProperties``) and its locale
  switch (description text may enrich; structure must not drift);
* QA tool schemas rendered from the same spec table: the 4 shared tools
  must have byte-identical ``description`` + ``parameters`` to their MCP
  counterparts, and QA must not expose ``ask_home_monitor``;
* ``execute_tool`` result key names (``events``/``total``/``sessions``/
  ``summaries``), ISO ``T`` datetime serialization, tz-aware time
  arguments, ``start_date``-only ``get_daily_summary``, and the
  ``{"summaries": []}`` empty-result envelope;
* the QA agent builds its tool list per request locale and feeds the
  shared renderer to the gateway.

Tests marked "NEW BEHAVIOUR" are the red tests for the refactor: they
assert the approved target (tz-aware parsing / ISO T / start_date-only),
not the pre-refactor drift.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy.orm import Session

from src.api.mcp.tools import list_tools
from src.models.daily_summary import DailySummary
from src.models.event_record import EventRecord
from src.models.llm_provider import LLMProvider
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.orchestration.qa.tools import build_qa_tools, execute_tool

pytestmark = pytest.mark.postgres

_SHARED_TOOLS = [
    "get_data_availability",
    "search_events",
    "get_sessions",
    "get_daily_summary",
]
_ALL_MCP_TOOLS = [*_SHARED_TOOLS, "ask_home_monitor"]


# ---------------------------------------------------------------------------
# MCP tools/list structure golden
# ---------------------------------------------------------------------------


def test_mcp_list_tools_structure_is_stable() -> None:
    tools = list_tools()["tools"]

    assert [tool["name"] for tool in tools] == _ALL_MCP_TOOLS
    for tool in tools:
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema.get("required", []), list)
        assert tool["description"]

    by_name = {tool["name"]: tool for tool in tools}
    assert "required" not in by_name["get_data_availability"]["inputSchema"]
    assert by_name["search_events"]["inputSchema"]["required"] == ["start_time", "end_time"]
    assert by_name["get_sessions"]["inputSchema"]["required"] == ["start_time", "end_time"]
    assert by_name["get_daily_summary"]["inputSchema"]["required"] == ["start_date"]
    assert by_name["ask_home_monitor"]["inputSchema"]["required"] == ["question"]


def test_mcp_list_tools_descriptions_switch_with_locale() -> None:
    zh = {tool["name"]: tool["description"] for tool in list_tools("zh-CN")["tools"]}
    en = {tool["name"]: tool["description"] for tool in list_tools("en-US")["tools"]}

    assert set(zh) == set(en) == set(_ALL_MCP_TOOLS)
    for name in _ALL_MCP_TOOLS:
        assert zh[name] != en[name]
        assert en[name]


# ---------------------------------------------------------------------------
# QA schema renderer golden + single-source guard
# ---------------------------------------------------------------------------


def test_qa_tools_shape_excludes_ask_and_covers_shared_four() -> None:
    tools = build_qa_tools("zh-CN")

    assert [tool["function"]["name"] for tool in tools] == _SHARED_TOOLS
    for tool in tools:
        assert tool["type"] == "function"
        function = tool["function"]
        assert function["description"]
        parameters = function["parameters"]
        assert parameters["type"] == "object"


def test_qa_and_mcp_tool_schemas_come_from_one_source() -> None:
    """Guard: MCP and QA render from the same spec table and cannot drift."""
    for locale in ("zh-CN", "en-US"):
        mcp_by_name = {tool["name"]: tool for tool in list_tools(locale)["tools"]}
        for qa_tool in build_qa_tools(locale):
            name = qa_tool["function"]["name"]
            assert name in mcp_by_name
            assert qa_tool["function"]["description"] == mcp_by_name[name]["description"]
            assert qa_tool["function"]["parameters"] == mcp_by_name[name]["inputSchema"]

    # QA's daily-summary call keeps only start_date required (MCP semantics).
    summary_tool = next(
        tool for tool in build_qa_tools("zh-CN") if tool["function"]["name"] == "get_daily_summary"
    )
    assert summary_tool["function"]["parameters"]["required"] == ["start_date"]


# ---------------------------------------------------------------------------
# execute_tool result goldens
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded_db(pg_db: Session) -> tuple[int, int]:
    """One source + success session + one event at 2026-03-15T10:00+08:00."""
    utc_moment = datetime(2026, 3, 15, 2, 0, 0, tzinfo=timezone.utc)  # 10:00 +08:00
    source = VideoSource(
        source_name="golden-src",
        camera_name="cam",
        location_name="客厅",
        source_type="local_directory",
        enabled=True,
    )
    pg_db.add(source)
    pg_db.flush()
    session = VideoSession(
        source_id=source.id,
        session_start_time=utc_moment - timedelta(minutes=5),
        session_end_time=utc_moment + timedelta(minutes=5),
        total_duration_seconds=600,
        analysis_status="success",
        summary_text="会话摘要",
        activity_level="low",
        main_subjects_json=["妈妈"],
        has_attention_event=False,
    )
    pg_db.add(session)
    pg_db.flush()
    pg_db.add(
        EventRecord(
            source_id=source.id,
            session_id=session.id,
            event_start_time=utc_moment,
            event_type="abnormal_stay",
            title="门口停留",
            summary="有人在门口停留",
            detail="详细",
            description="有人在门口停留",
        )
    )
    pg_db.commit()
    return session.id, utc_moment.year


def _run(db: Session, tool: str, args: dict[str, Any], locale: str = "zh-CN") -> dict[str, Any]:
    return json.loads(execute_tool(db, tool, args, locale=locale))


def test_qa_search_events_shape_and_iso_t_datetime(
    pg_db: Session, seeded_db: tuple[int, int]
) -> None:
    result = _run(
        pg_db,
        "search_events",
        {"start_time": "2026-03-15T00:00:00", "end_time": "2026-03-15T23:59:59"},
    )

    assert set(result) == {"events", "total"}
    assert result["total"] == 1
    event = result["events"][0]
    assert set(event) == {
        "id",
        "event_start_time",
        "event_type",
        "attention",
        "title",
        "summary",
        "subjects",
    }
    # NEW BEHAVIOUR: ISO ``T`` separator (was space via json.dumps default=str).
    assert "T" in event["event_start_time"]
    assert " " not in event["event_start_time"]


def test_qa_time_arguments_are_tz_aware(pg_db: Session, seeded_db: tuple[int, int]) -> None:
    """NEW BEHAVIOUR: tz offsets are honoured against timestamptz columns.

    The seeded event sits at 02:00Z == 10:00+08:00. A window expressed in
    +08:00 that does NOT cover 10:00 local must exclude it — the old
    naive-stripping parser mis-mapped this.
    """
    excluded = _run(
        pg_db,
        "search_events",
        {
            "start_time": "2026-03-15T00:00:00+08:00",
            "end_time": "2026-03-15T04:00:00+08:00",
        },
    )
    included = _run(
        pg_db,
        "search_events",
        {
            "start_time": "2026-03-15T09:00:00+08:00",
            "end_time": "2026-03-15T11:00:00+08:00",
        },
    )

    assert excluded["total"] == 0
    assert included["total"] == 1


def test_qa_get_sessions_shape(pg_db: Session, seeded_db: tuple[int, int]) -> None:
    session_id, _ = seeded_db
    result = _run(
        pg_db,
        "get_sessions",
        {"start_time": "2026-03-15T00:00:00", "end_time": "2026-03-15T23:59:59"},
    )

    assert set(result) == {"sessions"}
    assert [item["id"] for item in result["sessions"]] == [session_id]
    assert "T" in result["sessions"][0]["session_start_time"]


def test_qa_get_data_availability_shape(pg_db: Session, seeded_db: tuple[int, int]) -> None:
    result = _run(pg_db, "get_data_availability", {})

    assert set(result) == {
        "earliest_event_date",
        "latest_event_date",
        "total_event_count",
        "video_sources",
    }
    assert result["total_event_count"] == 1
    assert result["earliest_event_date"] == "2026-03-15"


def test_qa_get_daily_summary_accepts_start_date_only(
    pg_db: Session, seeded_db: tuple[int, int]
) -> None:
    """NEW BEHAVIOUR: end_date optional, defaults to start_date (MCP semantics)."""
    pg_db.add(
        DailySummary(
            summary_date=date(2026, 3, 15),
            summary_title="2026-03-15 家庭日报",
            overall_summary="平静的一天。",
            subject_sections_json=[],
            attention_items_json=[],
            event_count=1,
            generated_at=datetime(2026, 3, 16, 8, 0, 0),
        )
    )
    pg_db.commit()

    result = _run(pg_db, "get_daily_summary", {"start_date": "2026-03-15"})

    assert set(result) == {"summaries"}
    assert result["summaries"][0]["date"] == "2026-03-15"


def test_qa_get_daily_summary_empty_result_is_empty_list(
    pg_db: Session, seeded_db: tuple[int, int]
) -> None:
    """Empty daily-summary window stays ``{"summaries": []}`` (QA envelope)."""
    result = _run(pg_db, "get_daily_summary", {"start_date": "2025-01-01"})

    assert result == {"summaries": []}


def test_qa_unknown_tool_returns_error_object(pg_db: Session, seeded_db: tuple[int, int]) -> None:
    result = _run(pg_db, "no_such_tool", {})

    assert "unknown tool" in result["error"]


# ---------------------------------------------------------------------------
# Agent builds tools per request locale from the shared renderer
# ---------------------------------------------------------------------------


class _ToolCapturingGateway:
    def __init__(self) -> None:
        self.tools_seen: list[dict[str, Any]] | None = None

    def chat_completion_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float,
        max_tokens: int | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        self.tools_seen = tools
        return "回答", []

    def get_last_usage(self) -> None:
        return None


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
def test_qa_agent_feeds_locale_tools_to_gateway(
    pg_db: Session, seeded_db: tuple[int, int], locale: str
) -> None:
    from src.orchestration.qa.agent import QAAgent

    provider = LLMProvider(
        provider_name="golden-qa",
        api_base_url="http://localhost/v1",
        api_key="",
        model_name="fake",
        supports_tool_calling=True,
    )
    pg_db.add(provider)
    pg_db.commit()

    gateway = _ToolCapturingGateway()

    class _Provider:
        id = provider.id
        provider_name = "golden-qa"
        extra_config_json: dict[str, Any] = {}

    QAAgent(db=pg_db, gateway=gateway, provider=_Provider()).run(
        question="发生了什么",
        now=datetime(2026, 3, 15, 12, 0, 0, tzinfo=timezone.utc),
        timezone="Asia/Shanghai",
        locale=locale,
    )

    assert gateway.tools_seen is not None
    assert gateway.tools_seen == build_qa_tools(locale)
