"""Persist authorized S5 receipts against existing immutable handoffs."""

import sqlalchemy as sa

from alembic import op

revision = "0012_v13_s5_receipts"
down_revision = "0011_v13_review_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "v13_s5_receipts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("handoff_id", sa.String(36), sa.ForeignKey("v13_handoffs.id"), nullable=False),
        sa.Column("delivery_id", sa.String(36), sa.ForeignKey("v13_deliveries.id"), nullable=False),
        sa.Column("registered_by", sa.String(36), sa.ForeignKey("users.id")),
        sa.Column("receipt_id", sa.String(160), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("payload_ref", sa.JSON(), nullable=False),
        sa.UniqueConstraint("handoff_id", "receipt_id"),
    )
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='s4_app') THEN
        REVOKE UPDATE, DELETE, TRUNCATE ON v13_s5_receipts FROM s4_app;
        GRANT SELECT, INSERT ON v13_s5_receipts TO s4_app;
        END IF; END $$""")


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM v13_s5_receipts)")).scalar():
        raise RuntimeError("Restore an isolated verified backup to preserve the S5 receipt ledger")
    op.drop_table("v13_s5_receipts")
