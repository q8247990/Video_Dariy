"""Rename llm_usage_log/LLMUsageLog to llm_usage/LLMUsage.

Revision ID: 20261127_0033
Revises: 20261127_0032
Create Date: 2026-11-27 00:00:01.000000

The rename keeps every recorded usage row and the sequence value. It renames
the table, its primary key, its provider/session/checkpoint foreign keys, the
checkpoint unique constraint, the three date/provider-date/session indexes and
the id sequence. No column is added, dropped or retyped; the quota/usage
aggregation therefore reads numerically identical values.

``downgrade()`` applies the exact inverse.
"""

from typing import Sequence

from alembic import op

revision: str = "20261127_0033"
down_revision: str | None = "20261127_0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_RENAMES = (
    ("idx_llm_usage_log_date", "idx_llm_usage_date"),
    ("idx_llm_usage_log_provider_date", "idx_llm_usage_provider_date"),
    ("idx_llm_usage_log_session", "idx_llm_usage_session"),
)

CONSTRAINT_RENAMES = (
    ("llm_usage_log_pkey", "llm_usage_pkey"),
    ("llm_usage_log_provider_id_fkey", "llm_usage_provider_id_fkey"),
    ("fk_llm_usage_log_session", "fk_llm_usage_session"),
    ("fk_llm_usage_log_checkpoint", "fk_llm_usage_checkpoint"),
    ("uq_llm_usage_log_checkpoint", "uq_llm_usage_checkpoint"),
)


def _rename_schema(*, to_llm_usage: bool) -> None:
    """Apply one direction of the reversible identifier rename."""
    source_table = "llm_usage_log" if to_llm_usage else "llm_usage"
    target_table = "llm_usage" if to_llm_usage else "llm_usage_log"
    source_sequence = "llm_usage_log_id_seq" if to_llm_usage else "llm_usage_id_seq"
    target_sequence = "llm_usage_id_seq" if to_llm_usage else "llm_usage_log_id_seq"

    op.rename_table(source_table, target_table)
    op.execute(f'ALTER SEQUENCE "{source_sequence}" RENAME TO "{target_sequence}"')

    index_renames = INDEX_RENAMES
    constraint_renames = CONSTRAINT_RENAMES
    if not to_llm_usage:
        index_renames = tuple((new, old) for old, new in reversed(INDEX_RENAMES))
        constraint_renames = tuple((new, old) for old, new in reversed(CONSTRAINT_RENAMES))

    for old_name, new_name in index_renames:
        op.execute(f'ALTER INDEX "{old_name}" RENAME TO "{new_name}"')
    for old_name, new_name in constraint_renames:
        op.execute(f'ALTER TABLE "{target_table}" RENAME CONSTRAINT "{old_name}" TO "{new_name}"')


def upgrade() -> None:
    _rename_schema(to_llm_usage=True)


def downgrade() -> None:
    _rename_schema(to_llm_usage=False)
