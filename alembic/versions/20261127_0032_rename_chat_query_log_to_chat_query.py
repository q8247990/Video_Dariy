"""Rename chat_query_log/ChatQueryLog to chat_query/ChatQuery.

Revision ID: 20261127_0032
Revises: 20261127_0031
Create Date: 2026-11-27 00:00:00.000000

The rename keeps every recorded question/answer row and the sequence value.
It renames the table, its primary key, its provider foreign key, its created_at
index and the id sequence. No column is added, dropped or retyped.

``downgrade()`` applies the exact inverse.
"""

from typing import Sequence

from alembic import op

revision: str = "20261127_0032"
down_revision: str | None = "20261127_0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_RENAMES = (("idx_chat_query_log_created_at", "idx_chat_query_created_at"),)

CONSTRAINT_RENAMES = (
    ("chat_query", "chat_query_log_pkey", "chat_query_pkey"),
    ("chat_query", "chat_query_log_provider_id_fkey", "chat_query_provider_id_fkey"),
)


def _rename_schema(*, to_chat_query: bool) -> None:
    """Apply one direction of the reversible identifier rename."""
    source_table = "chat_query_log" if to_chat_query else "chat_query"
    target_table = "chat_query" if to_chat_query else "chat_query_log"
    source_sequence = "chat_query_log_id_seq" if to_chat_query else "chat_query_id_seq"
    target_sequence = "chat_query_id_seq" if to_chat_query else "chat_query_log_id_seq"

    op.rename_table(source_table, target_table)
    op.execute(f'ALTER SEQUENCE "{source_sequence}" RENAME TO "{target_sequence}"')

    index_renames = INDEX_RENAMES
    constraint_renames = CONSTRAINT_RENAMES
    if not to_chat_query:
        index_renames = tuple((new, old) for old, new in reversed(INDEX_RENAMES))
        constraint_renames = tuple(
            (table_name, new, old) for table_name, old, new in reversed(CONSTRAINT_RENAMES)
        )

    for old_name, new_name in index_renames:
        op.execute(f'ALTER INDEX "{old_name}" RENAME TO "{new_name}"')
    for table_name, old_name, new_name in constraint_renames:
        if table_name in {"chat_query_log", "chat_query"}:
            table_name = target_table
        op.execute(f'ALTER TABLE "{table_name}" RENAME CONSTRAINT "{old_name}" TO "{new_name}"')


def upgrade() -> None:
    _rename_schema(to_chat_query=True)


def downgrade() -> None:
    _rename_schema(to_chat_query=False)
