"""Drop the redundant mcp_call_log database audit table.

Revision ID: 20261127_0034
Revises: 20261127_0033
Create Date: 2026-11-27 00:00:02.000000

MCP tool calls are already retained in the structured file log, so the database
copy is redundant. drop 表不备份（用户明确豁免）.

``downgrade()`` recreates the original baseline columns and index. The timestamp
columns use ``TIMESTAMP WITH TIME ZONE`` because migration 20260825_0014 converted
the original naive columns in place; no server-side defaults are added.
"""

from typing import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261127_0034"
down_revision: str | None = "20261127_0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("mcp_call_log")


def downgrade() -> None:
    op.create_table(
        "mcp_call_log",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("request_json", sa.JSON(), nullable=True),
        sa.Column("response_json", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_mcp_call_log_tool_created",
        "mcp_call_log",
        ["tool_name", "created_at"],
        unique=False,
    )
