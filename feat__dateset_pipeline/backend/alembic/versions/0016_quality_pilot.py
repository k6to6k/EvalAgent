"""Optional references to separately versioned pilot records."""
import sqlalchemy as sa
from alembic import op

revision = "0016_quality_pilot"
down_revision = "0015_full_dual"


def upgrade() -> None:
    op.add_column("v13_units", sa.Column("pilot_ref", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM v13_units WHERE pilot_ref IS NOT NULL)")):
        raise RuntimeError("Export and archive pilot records before removing this column")
    op.drop_column("v13_units", "pilot_ref")
