"""Keep the original single-review references when moving to full dual."""

import sqlalchemy as sa
from alembic import op

revision = "0019_carryover_v13"
down_revision = "0018_learning_v13"


def upgrade() -> None:
    op.add_column("v13_imports", sa.Column("carryover_ref", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM v13_imports WHERE carryover_ref IS NOT NULL)")):
        raise RuntimeError("Archive the original review lineage before downgrade")
    op.drop_column("v13_imports", "carryover_ref")
