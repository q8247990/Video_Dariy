from sqlalchemy import Boolean, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base_class import Base


class HomeEntityProfile(Base):
    __tablename__ = "home_entity_profile"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    role_type: Mapped[str] = mapped_column(String(64), nullable=False)
    age_group: Mapped[str | None] = mapped_column(String(32), nullable=True)
    breed: Mapped[str | None] = mapped_column(String(128), nullable=True)
    appearance_desc: Mapped[str | None] = mapped_column(Text, nullable=True)
    personality_desc: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    image_path: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (Index("idx_home_entity_profile_type_enabled", "entity_type", "is_enabled"),)
