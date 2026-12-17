"""Persist source and plan task pauses separately from workflow state."""

import sqlalchemy as sa

from alembic import op

revision = "0013_v13_task_pause"
down_revision = "0012_v13_s5_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("v13_imports", "v13_batches"):
        op.add_column(table, sa.Column("tasks_paused_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for table in ("v13_batches", "v13_imports"):
        op.drop_column(table, "tasks_paused_at")
