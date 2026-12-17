"""Release previously sealed personal blind tasks, never the other seat."""
from alembic import op

revision = "0017_personal_review"
down_revision = "0016_quality_pilot"


def upgrade() -> None:
    op.execute("""
        WITH released AS (
            UPDATE v13_assignments a SET phase='REVIEW', status='OPEN'
            FROM v13_batches b
            WHERE a.batch_id=b.id AND b.state='BLIND_OPEN'
              AND b.sample_ledger->>'algorithm_version'='full-dual-cohen-gate.v1'
              AND a.active AND a.phase='BLIND' AND a.status='SEALED'
              AND EXISTS (SELECT 1 FROM v13_submissions s WHERE s.assignment_id=a.id AND s.phase='BLIND')
              AND NOT EXISTS (SELECT 1 FROM v13_submissions s WHERE s.assignment_id=a.id AND s.phase='REVIEW')
            RETURNING a.batch_id
        )
        UPDATE v13_batches SET state='REVIEW_OPEN' WHERE id IN (SELECT batch_id FROM released)
    """)


def downgrade() -> None:
    # Revealed candidates cannot be made blind again.
    pass
