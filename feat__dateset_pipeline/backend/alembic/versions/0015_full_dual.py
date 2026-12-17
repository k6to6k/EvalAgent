"""Freeze the workflow at import time without reinterpreting historical signatures."""
import sqlalchemy as sa
from alembic import op

revision = "0015_full_dual"
down_revision = "0014_v13_s2_continuation"


def upgrade() -> None:
    op.add_column("v13_imports", sa.Column("full_dual", sa.Boolean(), nullable=False, server_default=sa.false()))
    # Unplanned QA imports have no sealed assignments or SEC numbering to reinterpret.
    op.execute("""
        UPDATE v13_imports AS i SET full_dual = true
        WHERE NOT EXISTS (SELECT 1 FROM v13_batches AS b WHERE b.import_id = i.id)
        AND NOT EXISTS (SELECT 1 FROM v13_units AS u
                        WHERE u.import_id = i.id AND u.dataset LIKE 'SEC-%')
    """)
    op.alter_column("v13_imports", "full_dual", server_default=sa.true())


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM v13_imports WHERE full_dual)")):
        raise RuntimeError("Downgrade would reinterpret full-dual imports")
    op.drop_column("v13_imports", "full_dual")
