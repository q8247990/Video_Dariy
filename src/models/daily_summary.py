from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base_class import Base


class DailySummary(Base):
    __tablename__ = "daily_summary"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    summary_date: Mapped[date] = mapped_column(Date, unique=True, nullable=False)
    summary_title: Mapped[str | None] = mapped_column(String(128), nullable=True)
    overall_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject_sections_json: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    attention_items_json: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    event_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    provider_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("llm_provider.id", ondelete="SET NULL"), nullable=True
    )
    provider_name_snapshot: Mapped[str | None] = mapped_column(String(128), nullable=True)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )

    __table_args__ = (Index("idx_daily_summary_generated_at", "generated_at"),)
