"""Retire login accounts while preserving historical user references."""

import sqlalchemy as sa

from alembic import op

revision = "0010_user_deletion"
down_revision = "0009_preview_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_users_deleted_inactive", "users", "deleted_at IS NULL OR NOT active",
    )


def downgrade() -> None:
    op.drop_constraint("ck_users_deleted_inactive", "users", type_="check")
    op.drop_column("users", "deleted_at")
