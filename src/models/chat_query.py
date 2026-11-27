from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base


class ChatQuery(Base):
    __tablename__ = "chat_query"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_question: Mapped[str] = mapped_column(Text, nullable=False)
    parsed_condition_json: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    answer_text: Mapped[str] = mapped_column(Text, nullable=False)
    referenced_event_ids_json: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    provider_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("llm_provider.id", ondelete="SET NULL"), nullable=True
    )
    provider_name_snapshot: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (Index("idx_chat_query_created_at", "created_at"),)
