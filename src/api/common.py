"""Shared API helpers.

Provides the pagination helper used by every GET list endpoint so the
count/offset/limit pattern is not reimplemented per route.
"""

from typing import Any, Callable, TypeVar

from pydantic import BaseModel

from src.models.event_record import EventRecord
from src.models.video_session import VideoSession
from src.schemas.response import PaginatedData, PaginatedResponse, PaginationDetails

T = TypeVar("T", bound=BaseModel)

DEFAULT_PAGE_SIZE: int = 20

#: Upper bound for a client-supplied ``page_size`` (guards against oversized pages).
MAX_PAGE_SIZE: int = 100


def event_with_session_payload(
    event: EventRecord,
    session: VideoSession,
    **extra: Any,
) -> dict[str, Any]:
    """事件行 + session 投影的单一序列化实现（events 详情 / session 子事件共用）。"""
    return {
        **event.__dict__,
        "session_start_time": session.session_start_time,
        "session_total_duration_seconds": session.total_duration_seconds,
        "session_analysis_status": session.analysis_status,
        **extra,
    }


def paginate(
    query: Any,
    page: int,
    page_size: int,
    schema: type[T],
    *,
    transform: Callable[[Any], Any] | None = None,
) -> PaginatedResponse[T]:
    """对 SQLAlchemy query 执行分页并返回 PaginatedResponse。

    Args:
        query: SQLAlchemy query 对象（已应用过滤/排序）
        page: 页码（从 1 开始）
        page_size: 每页条数
        schema: Pydantic schema 类，用于 model_validate
        transform: 可选的转换函数 (row) -> dict，用于 join 查询等复杂场景
    """
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()

    if transform is not None:
        items = [schema.model_validate(transform(row)) for row in rows]
    else:
        items = [schema.model_validate(row) for row in rows]

    return PaginatedResponse(
        data=PaginatedData(
            list=items,
            pagination=PaginationDetails(page=page, page_size=page_size, total=total),
        )
    )
