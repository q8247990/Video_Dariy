# allow: SIZE_OK — the approved consolidation mandates this ONE module holds both
# the single execution core and the single tool spec table (a MOVE, no new module).
"""Shared tool core for the MCP and QA protocol wrappers.

MCP (``src/api/mcp/tools.py``) and QA (``src/orchestration/qa/tools.py``) are
protocol adapters over the SAME functionality the web pages expose. This
module is the single implementation of:

* execution: :class:`ToolQueryService` (delegating data queries to
  :class:`~src.orchestration.query.service.HomeQueryService`, with
  ``ask_home_monitor`` as the natural-language entry point) driven
  through :func:`dispatch_tool`;
* tool metadata: :func:`build_tool_specs` — one spec table (names,
  JSON-schema parameters, ``required``, ``additionalProperties``) that
  both wrappers render into their own envelope.

The only legitimate differences between the two wrappers are the
external envelope, error semantics, and auth/logging.
"""

import dataclasses
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy.orm import Session

from src.domain.limits import DEFAULT_TOOL_LIMIT
from src.orchestration.query.schemas import (
    DateRange,
    EventFilters,
    TimeRange,
)
from src.orchestration.query.service import HomeQueryService
from src.ports.llm_gateway import LLMGatewayFactoryPort
from src.services.home_timezone import get_home_timezone
from src.services.prompt_builder.locale_directive import (
    get_mcp_field_description,
    get_mcp_tool_description,
)


class ToolNotFoundError(ValueError):
    pass


class ToolArgumentError(ValueError):
    pass


class ToolQueryService:
    """Shared tool surface backed by HomeQueryService + QAService.

    ``session_playback_url_builder`` is caller-supplied so each transport
    wires its own signed URLs; the four data tools never need it (and
    QA, which excludes ``ask_home_monitor``, leaves it ``None``).

    ``qa_service_factory`` is an optional test seam / port injection:
    callers that want to substitute the underlying QA service (e.g.
    unit tests) may pass a ``Callable[[Session, Any], Any]`` that
    returns a service compatible with :class:`~src.orchestration.qa.service.QAService`.
    When ``None``, the default lazy-import path instantiates the real
    :class:`QAService` — preserving existing production behaviour.
    """

    def __init__(
        self,
        db: Session,
        *,
        session_playback_url_builder: Callable[[int], str] | None = None,
        llm_factory: LLMGatewayFactoryPort | None = None,
        qa_service_factory: Callable[[Session, Any], Any] | None = None,
    ):
        self.db = db
        self._session_playback_url_builder = session_playback_url_builder
        self._llm_factory = llm_factory
        self._qa_service_factory = qa_service_factory
        self._query_service = HomeQueryService(db)

    # ------------------------------------------------------------------
    # get_data_availability
    # ------------------------------------------------------------------

    def get_data_availability(self) -> dict:
        result = self._query_service.get_data_availability()
        payload = dataclasses.asdict(result)
        if result.earliest_event_date is not None:
            payload["earliest_event_date"] = str(result.earliest_event_date)
        if result.latest_event_date is not None:
            payload["latest_event_date"] = str(result.latest_event_date)
        return payload

    # ------------------------------------------------------------------
    # search_events
    # ------------------------------------------------------------------

    def search_events(
        self,
        *,
        start_time: str | None,
        end_time: str | None,
        subjects: list[str] | None = None,
        keywords: list[str] | None = None,
        event_types: list[str] | None = None,
        attention: bool | None = None,
        limit: int = DEFAULT_TOOL_LIMIT,
    ) -> dict:
        time_range = self._parse_time_range(start_time, end_time)

        filters = EventFilters(
            subjects=subjects or [],
            keywords=keywords or [],
            event_types=event_types or [],
            attention=attention,
            limit=limit,
        )

        events = self._query_service.search_events(time_range, filters)
        return {
            "events": [
                {
                    **dataclasses.asdict(e),
                    "event_start_time": e.event_start_time.isoformat(),
                }
                for e in events
            ],
            "total": len(events),
        }

    # ------------------------------------------------------------------
    # get_sessions
    # ------------------------------------------------------------------

    def get_sessions(
        self,
        *,
        start_time: str | None,
        end_time: str | None,
        subjects: list[str] | None = None,
        limit: int = DEFAULT_TOOL_LIMIT,
    ) -> dict:
        time_range = self._parse_time_range(start_time, end_time)

        sessions = self._query_service.get_sessions(
            time_range=time_range,
            subjects=subjects,
            limit=limit,
        )
        return {
            "sessions": [
                {
                    **dataclasses.asdict(s),
                    "session_start_time": s.session_start_time.isoformat(),
                    "session_end_time": s.session_end_time.isoformat(),
                }
                for s in sessions
            ],
        }

    # ------------------------------------------------------------------
    # get_daily_summary
    # ------------------------------------------------------------------

    def get_daily_summary(
        self,
        start_date: str,
        end_date: str | None = None,
    ) -> dict:
        try:
            sd = datetime.strptime(start_date, "%Y-%m-%d").date()
            ed = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else sd
        except ValueError as e:
            raise ToolArgumentError("date format must be YYYY-MM-DD") from e

        summaries = self._query_service.get_daily_summary(DateRange(start_date=sd, end_date=ed))

        if not summaries:
            raise ToolNotFoundError("summary not found")

        return {
            "summaries": [
                {
                    **dataclasses.asdict(s),
                    "date": str(s.date),
                }
                for s in summaries
            ],
        }

    # ------------------------------------------------------------------
    # ask_home_monitor
    # ------------------------------------------------------------------

    def ask_home_monitor(self, question: str, locale: str | None = None) -> dict:
        clean_question = question.strip()
        if not clean_question:
            raise ToolArgumentError("question is required")

        from src.orchestration.qa.schemas import QARequest, project_event_references

        if self._qa_service_factory is not None:
            service = self._qa_service_factory(self.db, self._llm_factory)
        else:
            from src.orchestration.qa.errors import QAProviderNotConfiguredError
            from src.orchestration.qa.service import QAService

            if self._llm_factory is None:
                raise QAProviderNotConfiguredError("QA requires a configured LLM gateway factory")
            service = QAService(self.db, llm_factory=self._llm_factory)
        result = service.answer(
            QARequest(
                question=clean_question,
                now=datetime.now(timezone.utc),
                timezone=get_home_timezone(self.db).key,
                write_query_log=False,
                request_source="mcp",
                locale=locale or "zh-CN",
            )
        )

        return {
            "answer_text": result.answer_text,
            "referenced_events": project_event_references(result.referenced_events),
            "referenced_sessions": [
                {
                    "id": item.id,
                    "playback_url": (
                        self._session_playback_url_builder(item.id)
                        if self._session_playback_url_builder is not None
                        else ""
                    ),
                }
                for item in result.referenced_sessions
            ],
        }

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_time_range(
        start_time: str | None,
        end_time: str | None,
    ) -> TimeRange:
        """解析 ISO datetime 字符串为 TimeRange（保留 tz offset，对齐 timestamptz 语义）。"""
        if not start_time or not end_time:
            raise ToolArgumentError("start_time and end_time are required")
        try:
            start = datetime.fromisoformat(start_time)
            end = datetime.fromisoformat(end_time)
        except ValueError as e:
            raise ToolArgumentError("invalid start_time or end_time") from e
        return TimeRange(start=start, end=end)


# ---------------------------------------------------------------------------
# Dispatch（唯一一张分发表；MCP 与 QA 共用）
# ---------------------------------------------------------------------------


def dispatch_tool(
    service: ToolQueryService,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    """Route ``tool_name`` to the matching :class:`ToolQueryService` method."""

    if tool_name == "get_data_availability":
        return service.get_data_availability()
    if tool_name == "search_events":
        return service.search_events(
            start_time=arguments.get("start_time"),
            end_time=arguments.get("end_time"),
            subjects=arguments.get("subjects"),
            keywords=arguments.get("keywords"),
            event_types=arguments.get("event_types"),
            attention=arguments.get("attention"),
            limit=arguments.get("limit", DEFAULT_TOOL_LIMIT),
        )
    if tool_name == "get_sessions":
        return service.get_sessions(
            start_time=arguments.get("start_time"),
            end_time=arguments.get("end_time"),
            subjects=arguments.get("subjects"),
            limit=arguments.get("limit", DEFAULT_TOOL_LIMIT),
        )
    if tool_name == "get_daily_summary":
        return service.get_daily_summary(
            start_date=_required_str(arguments, "start_date"),
            end_date=arguments.get("end_date"),
        )
    if tool_name == "ask_home_monitor":
        return service.ask_home_monitor(_required_str(arguments, "question"), locale=locale)
    raise ToolArgumentError(f"unknown tool: {tool_name}")


def _required_str(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str):
        raise ToolArgumentError(f"{key} is required")
    return value


# ---------------------------------------------------------------------------
# Tool metadata table（唯一一张 schema 表；MCP 与 QA 各自渲染自己的信封）
# ---------------------------------------------------------------------------

#: JSON-schema type fragments per parameter field（description 在渲染时按 locale
#: 从 ``src.services.prompt_builder.locale_directive`` 注入，工具描述同理）。
_FIELD_TYPES: dict[str, dict[str, Any]] = {
    "start_time": {"type": "string"},
    "end_time": {"type": "string"},
    "subjects": {"type": "array", "items": {"type": "string"}},
    "keywords": {"type": "array", "items": {"type": "string"}},
    "event_types": {"type": "array", "items": {"type": "string"}},
    "attention": {"type": "boolean"},
    "limit": {"type": "integer"},
    "start_date": {"type": "string"},
    "end_date": {"type": "string"},
    "question": {"type": "string"},
}

#: (tool name, ordered parameter fields, required fields) — render order is load-
#: bearing for the MCP ``tools/list`` golden.
_TOOL_SPECS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("get_data_availability", (), ()),
    (
        "search_events",
        (
            "start_time",
            "end_time",
            "subjects",
            "keywords",
            "event_types",
            "attention",
            "limit",
        ),
        ("start_time", "end_time"),
    ),
    (
        "get_sessions",
        ("start_time", "end_time", "subjects", "limit"),
        ("start_time", "end_time"),
    ),
    ("get_daily_summary", ("start_date", "end_date"), ("start_date",)),
    ("ask_home_monitor", ("question",), ("question",)),
)


def build_tool_specs(locale: str | None = None) -> list[dict[str, Any]]:
    """Render the ordered tool spec table for ``locale``.

    Each entry is ``{"name", "description", "inputSchema"}`` — the MCP
    transport returns it as the ``tools/list`` payload; the QA adapter
    wraps it in the OpenAI function-call envelope. Adding a tool or
    parameter here updates BOTH protocol surfaces by construction.
    """
    tools: list[dict[str, Any]] = []
    for name, fields, required in _TOOL_SPECS:
        input_schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                field: {
                    **_FIELD_TYPES[field],
                    "description": get_mcp_field_description(field, locale),
                }
                for field in fields
            },
        }
        if required:
            input_schema["required"] = list(required)
        input_schema["additionalProperties"] = False
        tools.append(
            {
                "name": name,
                "description": get_mcp_tool_description(name, locale),
                "inputSchema": input_schema,
            }
        )
    return tools


__all__ = [
    "ToolArgumentError",
    "ToolNotFoundError",
    "ToolQueryService",
    "build_tool_specs",
    "dispatch_tool",
]
