"""Isolated practice, sealed attempts and private feedback."""

import sqlalchemy as sa
from alembic import op

revision = "0018_learning_v13"
down_revision = "0017_personal_review"


def upgrade() -> None:
    op.create_table(
        "v13_learning_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("person_id", sa.String(100)),
        sa.Column("exercise_id", sa.String(36), sa.ForeignKey("v13_learning_records.id")),
        sa.Column("assignment_id", sa.String(36), sa.ForeignKey("v13_assignments.id")),
        sa.Column("record_ref", sa.JSON(), nullable=False),
        sa.UniqueConstraint("exercise_id", "person_id", name="uq_v13_learning_person_attempt"),
    )
    op.create_index("ix_v13_learning_kind_person", "v13_learning_records", ["kind", "person_id"])
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname='s4_app') THEN
            GRANT SELECT, INSERT ON v13_learning_records TO s4_app;
          END IF;
        END $$;
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM v13_learning_records)")):
        raise RuntimeError("Archive practice and feedback records before downgrade")
    op.drop_table("v13_learning_records")
