import json
import logging
from datetime import date, datetime

import pytest
from sqlalchemy.orm import Session

from src.api.mcp.auth import (
    MCP_LOG_FIELD_MAX_CHARS,
    MCP_LOG_TRUNCATION_MARKER,
    log_mcp_call,
)
from src.api.mcp.tools import call_tool, list_tools
from src.core.config import settings
from src.core.logging_config import RedactingJsonFormatter
from src.models.daily_summary import DailySummary
from src.models.event_record import EventRecord
from src.models.event_tag_rel import EventTagRel
from src.models.llm_provider import LLMProvider
from src.models.tag_definition import TagDefinition
from src.models.video_file import VideoFile
from src.models.video_session import VideoSession
from src.models.video_session_file_rel import VideoSessionFileRel
from src.models.video_source import VideoSource

MCP_LOGGER_NAME = "src.api.mcp.auth"


def _mcp_file_logs(caplog: pytest.LogCaptureFixture) -> list[dict]:
    formatter = RedactingJsonFormatter()
    return [
        json.loads(formatter.format(record))
        for record in caplog.records
        if record.name == MCP_LOGGER_NAME and record.getMessage() == "MCP tool call"
    ]


def _setup_source_session_event(db: Session) -> tuple[int, int, int]:
    source = VideoSource(
        source_name="source-1",
        camera_name="门口摄像头",
        location_name="门口",
        source_type="local_directory",
        enabled=True,
    )
    db.add(source)
    db.flush()

    session = VideoSession(
        source_id=source.id,
        session_start_time=datetime(2026, 2, 26, 15, 10, 0),
        session_end_time=datetime(2026, 2, 26, 15, 20, 0),
        total_duration_seconds=600,
        analysis_status="success",
    )
    db.add(session)
    db.flush()

    event = EventRecord(
        source_id=source.id,
        session_id=session.id,
        event_start_time=datetime(2026, 2, 26, 15, 12, 0),
        event_end_time=datetime(2026, 2, 26, 15, 14, 0),
        object_type="human",
        action_type="stay",
        title="门口停留",
        summary="一名人员在门口短暂停留。",
        detail="一名人员在门口短暂停留。",
        description="一名人员在门口短暂停留。",
    )
    db.add(event)
    db.commit()
    return source.id, session.id, event.id


def test_list_tools_exposes_all_tools() -> None:
    payload = list_tools()

    assert len(payload["tools"]) == 5
    assert {tool["name"] for tool in payload["tools"]} == {
        "get_data_availability",
        "get_sessions",
        "get_daily_summary",
        "search_events",
        "ask_home_monitor",
    }


def test_call_tool_get_daily_summary_success_and_log(
    pg_db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=MCP_LOGGER_NAME)
    pg_db.add(
        DailySummary(
            summary_date=date(2026, 2, 26),
            summary_title="2026-02-26 家庭日报",
            overall_summary="昨日门口有人短暂停留。",
            subject_sections_json=[],
            attention_items_json=[],
            event_count=1,
            generated_at=datetime(2026, 2, 27, 8, 0, 0),
        )
    )
    pg_db.commit()

    result = call_tool(
        db=pg_db,
        tool_name="get_daily_summary",
        arguments={"start_date": "2026-02-26"},
        source="robot-a",
        user_agent="pytest",
        session_id="session-a",
    )

    assert result["isError"] is False
    assert result["structuredContent"]["summaries"][0]["date"] == "2026-02-26"
    assert result["structuredContent"]["summaries"][0]["event_count"] == 1

    file_logs = _mcp_file_logs(caplog)
    assert len(file_logs) == 1
    file_log = file_logs[0]
    assert {
        "tool_name",
        "status",
        "source",
        "session_id",
        "user_agent",
        "request",
        "response",
    } <= file_log.keys()
    assert file_log["tool_name"] == "get_daily_summary"
    assert file_log["status"] == "ok"
    assert file_log["source"] == "robot-a"
    assert file_log["session_id"] == "session-a"
    assert file_log["user_agent"] == "pytest"
    assert json.loads(file_log["request"]) == {
        "arguments": {"start_date": "2026-02-26"},
        "_meta": {
            "source": "robot-a",
            "user_agent": "pytest",
            "session_id": "session-a",
        },
    }
    assert json.loads(file_log["response"]) == result


def test_mcp_file_log_truncates_text_fields_and_preserves_audit_metadata(
    pg_db: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=MCP_LOGGER_NAME)
    request = {
        "arguments": {"question": "问" * 2500},
        "_meta": {
            "source": "source-" + ("s" * 2500),
            "user_agent": "pytest",
            "session_id": "session-truncate",
        },
    }
    response = {"error": {"code": "INTERNAL_ERROR", "message": "e" * 2500}}

    log_mcp_call(pg_db, "get_daily_summary", request, response, "failed")

    file_log = _mcp_file_logs(caplog)[0]
    for field in ("source", "request", "response"):
        assert len(file_log[field]) == MCP_LOG_FIELD_MAX_CHARS
        assert file_log[field].endswith(MCP_LOG_TRUNCATION_MARKER)
    assert file_log["status"] == "error"
    assert file_log["tool_name"] == "get_daily_summary"
    assert file_log["session_id"] == "session-truncate"
    assert file_log["user_agent"] == "pytest"


def test_mcp_file_log_never_emits_mcp_token_or_authorization(
    pg_db: Session,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO, logger=MCP_LOGGER_NAME)
    raw_token = "unit-test-mcp-token-that-must-not-leak"
    monkeypatch.setattr(settings, "MCP_TOKEN", raw_token)
    request = {
        "arguments": {"authorization": f"Bearer {raw_token}", "question": raw_token},
        "_meta": {"source": "robot", "user_agent": "pytest", "session_id": "session-secret"},
    }

    log_mcp_call(pg_db, "get_daily_summary", request, {"structuredContent": {}}, "success")

    file_log = _mcp_file_logs(caplog)[0]
    serialized = json.dumps(file_log, ensure_ascii=False)
    assert raw_token not in serialized
    assert "Bearer " not in serialized
    request_summary = json.loads(file_log["request"])
    assert request_summary["arguments"]["authorization"] == "***"
    assert request_summary["arguments"]["question"] == "[REDACTED]"


def test_call_tool_search_and_media_paths(pg_db: Session) -> None:
    source_id, session_id, event_id = _setup_source_session_event(pg_db)
    tag = TagDefinition(tag_name="门口停留", tag_type="custom", enabled=True)
    pg_db.add(tag)
    pg_db.flush()
    pg_db.add(EventTagRel(event_id=event_id, tag_id=tag.id))
    video_file = VideoFile(
        source_id=source_id,
        file_name="1200_1740553920.mp4",
        file_path="/tmp/1200_1740553920.mp4",
        storage_type="local_file",
        file_format="mp4",
        start_time=datetime(2026, 2, 26, 15, 10, 0),
        end_time=datetime(2026, 2, 26, 15, 11, 0),
        parse_status="parsed",
    )
    pg_db.add(video_file)
    pg_db.flush()
    pg_db.add(VideoSessionFileRel(session_id=session_id, video_file_id=video_file.id, sort_index=1))
    pg_db.commit()

    search_result = call_tool(
        db=pg_db,
        tool_name="search_events",
        arguments={
            "start_time": "2026-02-26T00:00:00",
            "end_time": "2026-02-26T23:59:59",
            "keywords": ["停留"],
        },
        source=None,
        user_agent=None,
        session_id="session-b",
    )
    sessions_result = call_tool(
        db=pg_db,
        tool_name="get_sessions",
        arguments={
            "start_time": "2026-02-26T00:00:00",
            "end_time": "2026-02-26T23:59:59",
        },
        source=None,
        user_agent=None,
        session_id="session-b",
    )
    availability_result = call_tool(
        db=pg_db,
        tool_name="get_data_availability",
        arguments={},
        source=None,
        user_agent=None,
        session_id="session-b",
    )

    assert search_result["structuredContent"]["events"][0]["id"] == event_id
    assert search_result["structuredContent"]["events"][0]["title"] == "门口停留"
    assert sessions_result["structuredContent"]["sessions"][0]["id"] == session_id
    # PG timestamptz round-trips a tz-aware ISO string (``+08:00``
    # suffix); match the wall-clock prefix so the assertion is stable.
    assert sessions_result["structuredContent"]["sessions"][0]["session_start_time"].startswith(
        "2026-02-26T15:10:00"
    )
    assert availability_result["structuredContent"]["video_sources"][0]["name"] == "source-1"


def test_call_tool_ask_home_monitor_success(pg_db: Session, monkeypatch) -> None:
    _setup_source_session_event(pg_db)
    provider = LLMProvider(
        provider_name="qa-default",
        provider_type="qa_provider",
        api_base_url="https://example.com/v1",
        api_key="dummy-key",
        model_name="gpt-4o-mini",
        timeout_seconds=30,
        retry_count=1,
        enabled=True,
        supports_qa=True,
        is_default_qa=True,
        supports_vision=False,
        is_default_vision=False,
        supports_tool_calling=True,
    )
    pg_db.add(provider)
    pg_db.commit()

    import json

    _call_count = {"n": 0}

    def _mock_chat_completion_with_tools(
        self,
        messages,
        tools,
        temperature=0.2,
        max_tokens=None,
    ):
        del self, messages, tools, temperature, max_tokens
        _call_count["n"] += 1
        if _call_count["n"] == 1:
            arguments = {
                "start_time": "2026-02-26T00:00:00",
                "end_time": "2026-02-26T23:59:59",
            }
            return None, [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search_events", "arguments": json.dumps(arguments)},
                },
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "get_sessions", "arguments": json.dumps(arguments)},
                },
            ]
        return "昨天下午门口有短暂停留。", None

    monkeypatch.setattr(
        "src.providers.openai_client.OpenAIClient.chat_completion_with_tools",
        _mock_chat_completion_with_tools,
    )

    result = call_tool(
        db=pg_db,
        tool_name="ask_home_monitor",
        arguments={"question": "昨天下午门口发生了什么？"},
        source="robot-c",
        user_agent="pytest",
        session_id="session-c",
    )

    assert result["isError"] is False
    assert result["structuredContent"]["answer_text"] == "昨天下午门口有短暂停留。"
    assert len(result["structuredContent"]["referenced_events"]) >= 1
    assert len(result["structuredContent"]["referenced_sessions"]) >= 1


def test_call_tool_invalid_argument_returns_tool_error(
    pg_db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=MCP_LOGGER_NAME)
    result = call_tool(
        db=pg_db,
        tool_name="get_daily_summary",
        arguments={"date": "bad-date"},
        source=None,
        user_agent=None,
        session_id="session-d",
    )

    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "INVALID_ARGUMENT"

    file_log = _mcp_file_logs(caplog)[0]
    assert file_log["tool_name"] == "get_daily_summary"
    assert file_log["status"] == "error"
    assert file_log["source"] == "unknown"
    assert file_log["session_id"] == "session-d"
    assert file_log["user_agent"] == "unknown"
    response_summary = json.loads(file_log["response"])
    error_message = response_summary["structuredContent"]["error"]["message"]
    assert error_message
    assert response_summary == result
    assert json.loads(file_log["request"]) == {
        "arguments": {"date": "bad-date"},
        "_meta": {
            "source": "unknown",
            "user_agent": "unknown",
            "session_id": "session-d",
        },
    }
