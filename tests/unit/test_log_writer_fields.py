"""Freeze real database writer fields and the MCP structured file audit snapshot."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from src.api.mcp.auth import log_mcp_call
from src.core.logging_config import RedactingJsonFormatter
from src.models.chat_query import ChatQuery
from src.models.llm_provider import LLMProvider
from src.models.llm_usage import LLMUsage
from src.orchestration.qa.agent_strategy import AgentQAStrategy
from src.services.dispatch.claim import create_pending_task_run
from src.services.llm_qos import record_token_usage

COMMON_DEFAULT_COLUMNS = frozenset({"created_at", "updated_at"})
_INSERT_PATTERN = re.compile(
    r"INSERT\s+INTO\s+"
    r"(?:(?:\"[^\"]+\"|[A-Za-z_]\w*)\.)?"
    r"(?:\"(?P<quoted>[^\"]+)\"|(?P<plain>[A-Za-z_]\w*))\s*"
    r"\((?P<columns>[^)]+)\)",
    re.IGNORECASE | re.DOTALL,
)


def _insert_target(statement: str) -> tuple[str, frozenset[str]] | None:
    match = _INSERT_PATTERN.search(statement)
    if match is None:
        return None
    table = match.group("quoted") or match.group("plain")
    columns = frozenset(column.strip().strip('"') for column in match.group("columns").split(","))
    return table, columns


@contextmanager
def _capture_insert_columns(db: Session, table_name: str | None) -> Iterator[list[frozenset[str]]]:
    captured: list[frozenset[str]] = []
    bind = db.get_bind()

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        target = _insert_target(statement)
        if target is not None and (table_name is None or target[0] == table_name):
            captured.append(target[1])

    event.listen(bind, "before_cursor_execute", _before_cursor_execute)
    try:
        yield captured
    finally:
        event.remove(bind, "before_cursor_execute", _before_cursor_execute)


def _business_snapshot(row: Any) -> dict[str, Any]:
    common = COMMON_DEFAULT_COLUMNS | {"id"}
    return {
        column.name: getattr(row, column.name)
        for column in row.__table__.columns
        if column.name not in common
    }


def _assert_common_row_shape(row: Any) -> None:
    assert isinstance(row.id, int) and row.id > 0
    assert isinstance(row.created_at, datetime)
    assert isinstance(row.updated_at, datetime)


def _seed_provider(db: Session, name: str) -> LLMProvider:
    provider = LLMProvider(
        provider_name=name,
        provider_type="qa_provider",
        api_base_url="https://log-writer.example/v1",
        api_key="",
        model_name="log-writer-model",
        enabled=True,
        supports_qa=True,
        supports_vision=False,
        is_default_qa=True,
    )
    db.add(provider)
    db.flush()
    return provider


def test_task_run_pending_writer_insert_columns_and_full_business_snapshot(
    pg_db: Session,
) -> None:
    with _capture_insert_columns(pg_db, "task_run") as inserts:
        row, created = create_pending_task_run(
            pg_db,
            task_type="session_analysis",
            task_target_id=7701,
            detail_json={"priority": "hot", "recovery_attempt": 3},
        )

    assert created is True
    assert inserts == [
        COMMON_DEFAULT_COLUMNS
        | {
            "task_type",
            "task_target_id",
            "dedupe_key",
            "status",
            "cancel_requested",
            "retry_count",
            "recovery_attempt",
            "detail_json",
        }
    ]
    _assert_common_row_shape(row)
    assert _business_snapshot(row) == {
        "task_type": "session_analysis",
        "task_target_id": 7701,
        "dedupe_key": "session_analysis|7701",
        "status": "pending",
        "queue_task_id": None,
        "cancel_requested": False,
        "started_at": None,
        "finished_at": None,
        "retry_count": 0,
        "recovery_attempt": 3,
        "lease_owner": None,
        "last_heartbeat_at": None,
        "lease_expires_at": None,
        "message": None,
        "detail_json": {
            "priority": "hot",
            "recovery_attempt": 3,
            "dedupe_key": "session_analysis|7701",
        },
    }


def test_chat_query_writer_insert_columns_and_full_business_snapshot(
    pg_db: Session,
) -> None:
    provider = _seed_provider(pg_db, "chat-writer-provider")
    strategy = AgentQAStrategy(pg_db, gateway=object(), provider=provider)
    tool_calls = [{"round": 0, "tool": "search_events", "arguments": {"limit": 1}}]

    with _capture_insert_columns(pg_db, "chat_query") as inserts:
        strategy._write_agent_log(
            "昨天发生了什么？",
            "昨天豆豆在客厅活动。",
            tool_calls,
            [11, 12],
        )
    row = pg_db.query(ChatQuery).one()

    assert inserts == [
        COMMON_DEFAULT_COLUMNS
        | {
            "user_question",
            "parsed_condition_json",
            "answer_text",
            "referenced_event_ids_json",
            "provider_id",
            "provider_name_snapshot",
        }
    ]
    _assert_common_row_shape(row)
    assert _business_snapshot(row) == {
        "user_question": "昨天发生了什么？",
        "parsed_condition_json": {"mode": "agent", "tool_calls": tool_calls},
        "answer_text": "昨天豆豆在客厅活动。",
        "referenced_event_ids_json": [11, 12],
        "provider_id": provider.id,
        "provider_name_snapshot": "chat-writer-provider",
    }


def test_llm_usage_writer_insert_columns_and_full_business_snapshot(
    pg_db: Session,
) -> None:
    provider = _seed_provider(pg_db, "usage-writer-provider")

    with _capture_insert_columns(pg_db, "llm_usage") as inserts:
        record_token_usage(
            pg_db,
            provider_id=int(provider.id),
            provider_name_snapshot="usage-writer-snapshot",
            scene="qa_agent_loop",
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            session_id=None,
            analysis_checkpoint_id=None,
            now=datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc),
        )
        pg_db.flush()
    row = pg_db.query(LLMUsage).one()

    assert inserts == [
        COMMON_DEFAULT_COLUMNS
        | {
            "provider_id",
            "session_id",
            "analysis_checkpoint_id",
            "provider_name_snapshot",
            "usage_date",
            "scene",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
        }
    ]
    _assert_common_row_shape(row)
    assert _business_snapshot(row) == {
        "provider_id": provider.id,
        "session_id": None,
        "analysis_checkpoint_id": None,
        "provider_name_snapshot": "usage-writer-snapshot",
        "usage_date": date(2026, 11, 26),
        "scene": "qa_agent_loop",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }


def test_mcp_file_log_writer_avoids_db_and_preserves_full_business_snapshot(
    pg_db: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="src.api.mcp.auth")
    request = {
        "arguments": {"start_date": "2026-11-25"},
        "_meta": {"source": "robot", "user_agent": "pytest", "session_id": "mcp-7"},
    }
    response = {"content": [{"type": "text", "text": "ok"}], "isError": False}

    with _capture_insert_columns(pg_db, None) as inserts:
        log_mcp_call(pg_db, "get_daily_summary", request, response, "success")

    records = [
        record
        for record in caplog.records
        if record.name == "src.api.mcp.auth" and record.getMessage() == "MCP tool call"
    ]
    assert inserts == []
    assert len(records) == 1
    file_log = json.loads(RedactingJsonFormatter().format(records[0]))
    assert file_log["tool_name"] == "get_daily_summary"
    assert file_log["status"] == "ok"
    assert file_log["source"] == "robot"
    assert file_log["session_id"] == "mcp-7"
    assert file_log["user_agent"] == "pytest"
    assert json.loads(file_log["request"]) == request
    assert json.loads(file_log["response"]) == response
