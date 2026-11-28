"""Chat history read path for ``GET /chat/history``.

The endpoint used to build the ``ChatQuery`` query object inline. The list
semantics — newest-first by ``created_at`` with no per-user scoping — are
business rules and live here; pagination and the response envelope stay in
the transport layer (``src.api.pagination.paginate``).

Nothing in this module writes; commits stay out of read paths.
"""

from __future__ import annotations

from sqlalchemy.orm import Query, Session

from src.models.chat_query import ChatQuery


def chat_history_query(db: Session) -> Query[ChatQuery]:
    """Return the ordered base query the shared paginator consumes."""

    return db.query(ChatQuery).order_by(ChatQuery.created_at.desc())


__all__ = ["chat_history_query"]
