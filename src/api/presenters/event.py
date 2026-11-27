"""Event response projections shared by API endpoints."""

from typing import Any

from src.models.event_record import EventRecord
from src.models.video_session import VideoSession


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
