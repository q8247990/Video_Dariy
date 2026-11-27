"""Rename the task lifecycle entity from task_log/TaskLog to task_run/TaskRun.

Revision ID: 20261127_0031
Revises: 20261125_0030
Create Date: 2026-11-27 00:00:00.000000

The migration preserves every lifecycle row and sequence value. It renames the
main table, all four correlation columns, indexes, constraints and the sequence.
Foreign-key constraints are renamed in place, so ``task_delivery`` keeps
``ON DELETE CASCADE`` and the three audit/ledger tables keep ``ON DELETE SET
NULL``. The active-dedupe partial unique index is renamed, never dropped.

``pipeline_transition_log.aggregate_type`` is an internal aggregate identifier,
not a lifecycle status. Existing ``TaskLog`` audit values are rewritten to
``TaskRun`` and its CHECK constraint is recreated around the same two aggregate
kinds. No task/session status value or state-machine edge changes.

``downgrade()`` applies the exact inverse, including the aggregate literal.
"""

from typing import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261127_0031"
down_revision: str | None = "20261125_0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMN_TYPES = (
    ("task_delivery", sa.Integer(), False),
    ("outbox_event", sa.BigInteger(), True),
    ("pipeline_transition_log", sa.BigInteger(), True),
    ("daily_summary_generation_attempt", sa.BigInteger(), True),
)

INDEX_RENAMES = (
    ("ix_task_log_queue_task_id", "ix_task_run_queue_task_id"),
    ("idx_task_log_status_type", "idx_task_run_status_type"),
    ("idx_task_log_created_at", "idx_task_run_created_at"),
    (
        "idx_task_log_target_type_status_created",
        "idx_task_run_target_type_status_created",
    ),
    ("idx_task_log_type_target_status", "idx_task_run_type_target_status"),
    ("idx_task_log_lease_expires_at", "idx_task_run_lease_expires_at"),
    ("ux_task_log_active_dedupe_key", "ux_task_run_active_dedupe_key"),
    ("uq_outbox_event_pending_task_log", "uq_outbox_event_pending_task_run"),
)

CONSTRAINT_RENAMES = (
    ("task_run", "task_log_pkey", "task_run_pkey"),
    ("task_run", "ck_task_log_status", "ck_task_run_status"),
    ("task_delivery", "uq_task_delivery_task_log_id", "uq_task_delivery_task_run_id"),
    (
        "task_delivery",
        "task_delivery_task_log_id_fkey",
        "task_delivery_task_run_id_fkey",
    ),
    ("outbox_event", "uq_outbox_event_task_log_id", "uq_outbox_event_task_run_id"),
    ("outbox_event", "fk_outbox_event_task_log", "fk_outbox_event_task_run"),
    (
        "pipeline_transition_log",
        "fk_pipeline_transition_log_task_log",
        "fk_pipeline_transition_log_task_run",
    ),
    (
        "daily_summary_generation_attempt",
        "fk_daily_summary_attempt_task_log",
        "fk_daily_summary_attempt_task_run",
    ),
)

AGGREGATE_CHECK_NAME = "ck_pipeline_transition_log_aggregate_type"


def _rename_schema(*, to_task_run: bool) -> None:
    """Apply one direction of the reversible identifier rename."""
    source_table = "task_log" if to_task_run else "task_run"
    target_table = "task_run" if to_task_run else "task_log"
    source_column = "task_log_id" if to_task_run else "task_run_id"
    target_column = "task_run_id" if to_task_run else "task_log_id"
    source_sequence = "task_log_id_seq" if to_task_run else "task_run_id_seq"
    target_sequence = "task_run_id_seq" if to_task_run else "task_log_id_seq"
    source_aggregate = "TaskLog" if to_task_run else "TaskRun"
    target_aggregate = "TaskRun" if to_task_run else "TaskLog"

    op.rename_table(source_table, target_table)
    op.execute(f'ALTER SEQUENCE "{source_sequence}" RENAME TO "{target_sequence}"')

    for table_name, column_type, nullable in COLUMN_TYPES:
        op.alter_column(
            table_name,
            source_column,
            new_column_name=target_column,
            existing_type=column_type,
            existing_nullable=nullable,
        )

    index_renames = INDEX_RENAMES
    constraint_renames = CONSTRAINT_RENAMES
    if not to_task_run:
        index_renames = tuple((new, old) for old, new in reversed(INDEX_RENAMES))
        constraint_renames = tuple(
            (table_name, new, old) for table_name, old, new in reversed(CONSTRAINT_RENAMES)
        )

    for old_name, new_name in index_renames:
        op.execute(f'ALTER INDEX "{old_name}" RENAME TO "{new_name}"')
    for table_name, old_name, new_name in constraint_renames:
        if table_name in {"task_log", "task_run"}:
            table_name = target_table
        op.execute(f'ALTER TABLE "{table_name}" RENAME CONSTRAINT "{old_name}" TO "{new_name}"')

    op.drop_constraint(AGGREGATE_CHECK_NAME, "pipeline_transition_log", type_="check")
    op.execute(
        sa.text(
            "UPDATE pipeline_transition_log SET aggregate_type = :target "
            "WHERE aggregate_type = :source"
        ).bindparams(target=target_aggregate, source=source_aggregate)
    )
    op.create_check_constraint(
        AGGREGATE_CHECK_NAME,
        "pipeline_transition_log",
        f"aggregate_type IN ('VideoSession', '{target_aggregate}')",
    )


def upgrade() -> None:
    _rename_schema(to_task_run=True)


def downgrade() -> None:
    _rename_schema(to_task_run=False)
