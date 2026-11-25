"""Drop the webhook feature: tables + all webhook_push rows.

Revision ID: 20261125_0030
Revises: 20261124_0029
Create Date: 2026-11-25 10:00:00.000000

Why this migration exists
-------------------------
The webhook feature (subscriptions, delivery task, delivery logs,
``/api/v1/webhooks`` endpoints) is removed from the product entirely.
The application code that wrote ``TaskType.WEBHOOK_PUSH`` task logs,
``TaskDelivery`` intents and outbox rows is deleted alongside this
migration; nothing in the shipped code path references either table
anymore.

Changes (upgrade order matters)
-------------------------------
1. Delete ``pipeline_transition_log`` audit rows correlated to
   ``webhook_push`` task logs. ``task_log`` is not dropped, so the FK
   (``ON DELETE SET NULL``) would merely NULL the correlation id —
   but the audit rows describe a retired feature and are pruned with it.
2. Delete ``task_delivery`` ledger rows pointing at those task logs
   (``task_log_id`` is a UNIQUE non-FK integer column, so the ledger
   rows must go BEFORE the main rows or they would dangle).
3. Delete the retired ``outbox_event`` rows for the webhook task name.
   (``task_log_id`` there is a nullable FK with ``ON DELETE SET NULL``
   since 20261124_0029; deleting first keeps the table honest.)
4. Delete the ``webhook_push`` ``task_log`` rows themselves.
   ``task_log.task_type`` has NO CHECK constraint (20260928_0026 only
   constrains ``status``), so retiring the value needs no DDL.
5. Drop ``webhook_delivery_log`` (index first; its FK to
   ``webhook_config`` dies with the table).
6. Drop ``webhook_config`` (index first).

Downgrade recreates both tables in their CURRENT schema state (the
post-20260904_0022 shape: ``event_subscriptions_json`` exists, the
legacy ``event_types_json`` does NOT; timestamps are TIMESTAMPTZ per
20260825_0014). Recreated tables are empty — the deleted task-log /
audit rows are not restored.
"""

from typing import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261125_0030"
down_revision: str | None = "20261124_0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_WEBHOOK_TASK_NAME = "src.tasks.webhook.send_webhook_task"
_WEBHOOK_TASK_TYPE = "webhook_push"


def upgrade() -> None:
    # 1. Audit rows for webhook task logs first (FK would only NULL,
    #    but the history belongs to the retired feature).
    op.execute(
        sa.text(
            "DELETE FROM pipeline_transition_log "
            "WHERE task_log_id IN "
            "(SELECT id FROM task_log WHERE task_type = :task_type)"
        ).bindparams(task_type=_WEBHOOK_TASK_TYPE)
    )
    # 2. Dispatch-intent ledger before the main rows it points at.
    op.execute(
        sa.text(
            "DELETE FROM task_delivery "
            "WHERE task_log_id IN "
            "(SELECT id FROM task_log WHERE task_type = :task_type)"
        ).bindparams(task_type=_WEBHOOK_TASK_TYPE)
    )
    # 3. Retired outbox rows for the webhook task name.
    op.execute(
        sa.text("DELETE FROM outbox_event WHERE task_name = :task_name").bindparams(
            task_name=_WEBHOOK_TASK_NAME
        )
    )
    # 4. The webhook task logs themselves.
    op.execute(
        sa.text("DELETE FROM task_log WHERE task_type = :task_type").bindparams(
            task_type=_WEBHOOK_TASK_TYPE
        )
    )
    # 5. Delivery log table (child) before the config table (parent).
    op.drop_index("ix_webhook_delivery_log_webhook_id", table_name="webhook_delivery_log")
    op.drop_table("webhook_delivery_log")
    # 6. Subscription config table.
    op.drop_index("idx_webhook_config_enabled", table_name="webhook_config")
    op.drop_table("webhook_config")


def downgrade() -> None:
    op.create_table(
        "webhook_config",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("url", sa.String(length=1024), nullable=False),
        sa.Column("headers_json", sa.JSON(), nullable=True),
        sa.Column("event_subscriptions_json", sa.JSON(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        # No server default here: the baseline DDL created these columns
        # without one and 20260825_0014 only widened the type; the ORM
        # (src.db.base_class.Base) stamps them on the Python side.
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_webhook_config_enabled", "webhook_config", ["enabled"])

    op.create_table(
        "webhook_delivery_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "webhook_id",
            sa.Integer(),
            sa.ForeignKey("webhook_config.id"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.String(length=1024), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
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
    )
    op.create_index("ix_webhook_delivery_log_webhook_id", "webhook_delivery_log", ["webhook_id"])
