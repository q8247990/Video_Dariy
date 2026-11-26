import json
from typing import Any

from sqlalchemy.orm import Session

from src.api.mcp.auth import log_mcp_call
from src.core.config import settings
from src.orchestration.container_holder import get_container
from src.orchestration.qa.errors import QAProviderInvokeError, QAProviderNotConfiguredError
from src.orchestration.query.tool_service import (
    ToolArgumentError,
    ToolNotFoundError,
    ToolQueryService,
    build_tool_specs,
    dispatch_tool,
)

MCP_ERROR_INVALID_ARGUMENT = "INVALID_ARGUMENT"
MCP_ERROR_NOT_FOUND = "NOT_FOUND"
MCP_ERROR_INTERNAL = "INTERNAL_ERROR"

LATEST_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", LATEST_PROTOCOL_VERSION}


def negotiate_protocol_version(requested_version: str) -> str:
    if requested_version in SUPPORTED_PROTOCOL_VERSIONS:
        return requested_version
    return LATEST_PROTOCOL_VERSION


def _build_session_playback_url(session_id: int) -> str:
    return f"{settings.API_V1_STR}/media/sessions/{session_id}/playback"


def _build_tool_service(db: Session) -> ToolQueryService:
    """MCP transport 的 ToolQueryService 接线：LLM factory 走组合根，URL builder 走本层。"""
    return ToolQueryService(
        db,
        session_playback_url_builder=_build_session_playback_url,
        llm_factory=get_container().llm_factory,
    )


def _tool_result(payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "structuredContent": payload,
        "isError": is_error,
    }


def _tool_error(code: str, message: str) -> dict[str, Any]:
    return _tool_result({"error": {"code": code, "message": message}}, is_error=True)


def list_tools(locale: str | None = None) -> dict[str, Any]:
    """MCP renderer：spec 表直通 ``tools/list``（结构受 golden 保护）。"""
    return {
        "tools": [
            {
                "name": spec["name"],
                "description": spec["description"],
                "inputSchema": spec["inputSchema"],
            }
            for spec in build_tool_specs(locale)
        ]
    }


def call_tool(
    db: Session,
    tool_name: str,
    arguments: dict[str, Any],
    source: str | None,
    user_agent: str | None,
    session_id: str | None,
    locale: str | None = None,
) -> dict[str, Any]:
    request_data = {
        "arguments": arguments,
        "_meta": {
            "source": source or "unknown",
            "user_agent": user_agent or "unknown",
            "session_id": session_id or "unknown",
        },
    }
    service = _build_tool_service(db)

    try:
        response = dispatch_tool(service, tool_name, arguments, locale=locale)
    except ToolArgumentError as exc:
        error_result = _tool_error(MCP_ERROR_INVALID_ARGUMENT, str(exc))
        log_mcp_call(db, tool_name, request_data, error_result, "failed")
        return error_result
    except ToolNotFoundError as exc:
        error_result = _tool_error(MCP_ERROR_NOT_FOUND, str(exc))
        log_mcp_call(db, tool_name, request_data, error_result, "failed")
        return error_result
    except QAProviderNotConfiguredError:
        error_result = _tool_error(MCP_ERROR_INTERNAL, "no qa provider configured")
        log_mcp_call(db, tool_name, request_data, error_result, "failed")
        return error_result
    except QAProviderInvokeError as exc:
        error_result = _tool_error(MCP_ERROR_INTERNAL, str(exc))
        log_mcp_call(db, tool_name, request_data, error_result, "failed")
        return error_result

    result = _tool_result(response)
    log_mcp_call(db, tool_name, request_data, result, "success")
    return result
