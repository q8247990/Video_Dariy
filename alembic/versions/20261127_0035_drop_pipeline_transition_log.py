"""Drop the redundant pipeline_transition_log database audit table.

Revision ID: 20261127_0035
Revises: 20261127_0034
Create Date: 2026-11-27 00:00:03.000000

``TaskRun.detail_json["transition"]`` already stores the latest transition's
``from`` / ``to`` / ``reason`` / ``source`` in the same transaction as the CAS.
The inline trace intentionally shares TaskRun's 7-day retention window.
drop 表不备份（用户明确豁免）.

``downgrade()`` recreates the original 20260902_0021 DDL as subsequently renamed
by 20261127_0031, including the task_run FK, aggregate-type CHECK, and indexes.
"""

from typing import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261127_0035"
down_revision: str | None = "20261127_0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("pipeline_transition_log")


def downgrade() -> None:
    op.create_table(
        "pipeline_transition_log",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("aggregate_type", sa.String(length=32), nullable=False),
        sa.Column("aggregate_id", sa.BigInteger(), nullable=False),
        sa.Column("from_status", sa.String(length=32), nullable=False),
        sa.Column("to_status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=128), nullable=True),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("task_run_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_pipeline_transition_log"),
    )
    op.create_check_constraint(
        "ck_pipeline_transition_log_aggregate_type",
        "pipeline_transition_log",
        "aggregate_type IN ('VideoSession', 'TaskRun')",
    )
    op.create_index(
        "idx_pipeline_transition_log_agg",
        "pipeline_transition_log",
        ["aggregate_type", "aggregate_id", "occurred_at"],
        unique=False,
    )
    op.create_index(
        "idx_pipeline_transition_log_task",
        "pipeline_transition_log",
        ["task_run_id", "occurred_at"],
        unique=False,
    )
    op.create_foreign_key(
        "fk_pipeline_transition_log_task_run",
        "pipeline_transition_log",
        "task_run",
        ["task_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
