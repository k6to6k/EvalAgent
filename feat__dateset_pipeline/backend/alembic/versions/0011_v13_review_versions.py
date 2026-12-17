"""Keep successive sealed review versions without overwriting the original."""

import sqlalchemy as sa

from alembic import op

revision = "0011_v13_review_versions"
down_revision = "0010_user_deletion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("v13_submissions", sa.Column("version", sa.Integer(), server_default="1", nullable=False))
    op.add_column("v13_verifications", sa.Column("submission_version", sa.Integer(), server_default="1", nullable=False))
    op.drop_constraint("v13_submissions_assignment_id_phase_key", "v13_submissions", type_="unique")
    op.create_unique_constraint("uq_v13_submission_version", "v13_submissions", ["assignment_id", "phase", "version"])
    op.create_unique_constraint("uq_v13_submission_request", "v13_submissions", ["assignment_id", "phase", "idempotency_key"])
    op.create_check_constraint("ck_v13_review_version", "v13_submissions", "version = 1 OR (phase = 'REVIEW' AND version > 1)")
    op.drop_constraint("uq_v13_verification_assignment_revision", "v13_verifications", type_="unique")
    op.create_unique_constraint("uq_v13_verification_review_version", "v13_verifications",
                                ["assignment_id", "content_revision", "submission_version"])


def downgrade() -> None:
    # The original uniqueness rules reject a rollback if it would discard sealed history.
    op.create_unique_constraint("uq_v13_verification_assignment_revision", "v13_verifications", ["assignment_id", "content_revision"])
    op.create_unique_constraint("v13_submissions_assignment_id_phase_key", "v13_submissions", ["assignment_id", "phase"])
    op.drop_constraint("uq_v13_verification_review_version", "v13_verifications", type_="unique")
    op.drop_constraint("ck_v13_review_version", "v13_submissions", type_="check")
    op.drop_constraint("uq_v13_submission_request", "v13_submissions", type_="unique")
    op.drop_constraint("uq_v13_submission_version", "v13_submissions", type_="unique")
    op.drop_column("v13_verifications", "submission_version")
    op.drop_column("v13_submissions", "version")
