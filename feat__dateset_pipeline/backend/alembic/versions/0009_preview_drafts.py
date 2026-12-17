"""Store synthetic preview drafts in PostgreSQL."""

import sqlalchemy as sa

from alembic import op

revision = "0009_preview_drafts"
down_revision = "0008_eval_harness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "preview_drafts",
        sa.Column("owner", sa.String(64), primary_key=True),
        sa.Column("task", sa.String(32), primary_key=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 's4_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON preview_drafts TO s4_app;
          END IF;
        END $$;
    """)


def downgrade() -> None:
    op.drop_table("preview_drafts")
