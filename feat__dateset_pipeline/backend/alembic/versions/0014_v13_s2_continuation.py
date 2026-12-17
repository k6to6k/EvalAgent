"""Persist S2 receipt and per-question comparison evidence references."""

import sqlalchemy as sa

from alembic import op

revision = "0014_v13_s2_continuation"
down_revision = "0013_v13_task_pause"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("v13_imports", sa.Column("s2_receipt_ref", sa.JSON(), nullable=True))
    op.add_column("v13_units", sa.Column("s2_comparison_ref", sa.JSON(), nullable=True))
    op.create_index("ix_v13_imports_parent_import_id", "v13_imports", ["parent_import_id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM v13_imports WHERE s2_receipt_ref IS NOT NULL)")).scalar():
        raise RuntimeError("Restore an isolated verified backup to preserve recorded S2 continuation evidence")
    op.drop_index("ix_v13_imports_parent_import_id", table_name="v13_imports")
    op.drop_column("v13_units", "s2_comparison_ref")
    op.drop_column("v13_imports", "s2_receipt_ref")
