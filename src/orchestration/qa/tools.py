"""QA protocol adapter for the shared tool core.

Renders the single tool spec table (:func:`build_tool_specs`) into the
OpenAI function-calling envelope and executes tool calls through the one
execution core (:func:`src.orchestration.query.tool_service.dispatch_tool`).

Only the QA-side envelope differs from MCP: unknown/argument errors are
returned to the model as ``{"error": ...}`` objects instead of MCP tool
errors, and an empty ``get_daily_summary`` window is a normal
``{"summaries": []}`` answer rather than a NOT_FOUND.
"""

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from src.orchestration.query.tool_service import (
    ToolArgumentError,
    ToolNotFoundError,
    ToolQueryService,
    build_tool_specs,
    dispatch_tool,
)

logger = logging.getLogger(__name__)

#: ``ask_home_monitor`` would recurse into the QA agent itself; the QA
#: surface only exposes the four data tools.
_QA_EXCLUDED_TOOLS = frozenset({"ask_home_monitor"})


def build_qa_tools(locale: str | None = None) -> list[dict[str, Any]]:
    """QA 工具 schema（OpenAI function-calling 信封），来自唯一 spec 表。"""
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["inputSchema"],
            },
        }
        for spec in build_tool_specs(locale)
        if spec["name"] not in _QA_EXCLUDED_TOOLS
    ]


def execute_tool(
    db: Session,
    tool_name: str,
    arguments: dict[str, Any],
    locale: str | None = None,
) -> str:
    """执行工具调用，返回 JSON 字符串结果。"""
    service = ToolQueryService(db)

    try:
        result = dispatch_tool(service, tool_name, arguments, locale=locale)
    except ToolNotFoundError as e:
        # QA 协议层语义：空日报是合法答案，不是错误。
        result = {"summaries": []} if tool_name == "get_daily_summary" else {"error": str(e)}
    except ToolArgumentError as e:
        result = {"error": str(e)}
    except Exception as e:
        logger.warning("Tool execution failed: %s(%s) -> %s", tool_name, arguments, e)
        result = {"error": str(e)}

    return json.dumps(result, ensure_ascii=False)
