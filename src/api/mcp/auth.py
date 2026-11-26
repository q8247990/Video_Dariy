import hmac
import json
import logging
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.core.logging_config import redact
from src.models.mcp_call_log import McpCallLog
from src.services.system_config_registry import MCP_ENABLED, get_config, get_mcp_token

logger = logging.getLogger(__name__)

MCP_LOG_FIELD_MAX_CHARS = 2000
MCP_LOG_TRUNCATION_MARKER = "...[truncated]"


def _truncate_log_text(value: str) -> str:
    """Redact then bound one MCP log field, including the truncation marker."""
    redacted = redact(value)
    if len(redacted) <= MCP_LOG_FIELD_MAX_CHARS:
        return redacted
    prefix_length = MCP_LOG_FIELD_MAX_CHARS - len(MCP_LOG_TRUNCATION_MARKER)
    return redacted[:prefix_length] + MCP_LOG_TRUNCATION_MARKER


def _summarize_payload(payload: dict[str, Any]) -> str:
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return _truncate_log_text(serialized)


def _emit_mcp_file_log(
    tool_name: str,
    request_json: dict[str, Any],
    response_json: dict[str, Any],
    status: str,
) -> None:
    metadata = request_json.get("_meta", {})
    if not isinstance(metadata, dict):
        metadata = {}
    logger.info(
        "MCP tool call",
        extra={
            "tool_name": _truncate_log_text(tool_name),
            "status": "ok" if status == "success" else "error",
            "source": _truncate_log_text(str(metadata.get("source") or "unknown")),
            "session_id": _truncate_log_text(str(metadata.get("session_id") or "unknown")),
            "user_agent": _truncate_log_text(str(metadata.get("user_agent") or "unknown")),
            "request": _summarize_payload(request_json),
            "response": _summarize_payload(response_json),
        },
    )


def is_mcp_enabled(db: Session) -> bool:
    return bool(get_config(db, MCP_ENABLED))


def is_token_valid(db: Session, token: str | None) -> bool:
    if not token:
        return False
    return hmac.compare_digest(token.strip(), get_mcp_token(db))


def authorize(db: Session, token: str | None) -> str | None:
    if not is_mcp_enabled(db):
        return "mcp service is disabled"
    if not is_token_valid(db, token):
        return "invalid mcp token"
    return None


def log_mcp_call(
    db: Session,
    tool_name: str,
    request_json: dict[str, Any],
    response_json: dict[str, Any],
    status: str,
) -> None:
    """Emit a bounded file audit record and persist the legacy database row.

    The file record is emitted first so it survives a database logging failure.
    The audit row uses its own short transaction so a failed log write can
    never roll back the tool's business changes. ``SQLAlchemyError`` is the
    only expected failure mode (constraint/connectivity); programming errors
    still propagate.
    """
    _emit_mcp_file_log(tool_name, request_json, response_json, status)
    try:
        db.add(
            McpCallLog(
                tool_name=tool_name,
                request_json=request_json,
                response_json=response_json,
                status=status,
            )
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning(
            "Failed to persist MCP audit log (tool=%s, status=%s)",
            tool_name,
            status,
            exc_info=True,
        )
