"""Normalize v1.7 indices. Old single-verification imports already used business codes."""
import sqlalchemy as sa
from alembic import op

revision = "0021_sec_business_codes"
down_revision = "0020_native_s5"


def upgrade():
    # Intermediate codes avoid immediate uniqueness conflicts for multi-dataset imports.
    # Preserve sealed JSON, original unit identifiers and all submission fingerprints.
    for table in ("v13_units", "v13_batches", "s5_entries"):
        scope = "" if table == "s5_entries" else " AND import_id IN (SELECT id FROM v13_imports WHERE full_dual)"
        op.execute(f"""UPDATE {table} SET dataset = CASE dataset
            WHEN 'SEC-D1' THEN '_v17_acl' WHEN 'SEC-D3' THEN '_v17_poison'
            WHEN 'SEC-D4' THEN '_v17_mia' END
            WHERE dataset IN ('SEC-D1','SEC-D3','SEC-D4'){scope}""")
        op.execute(f"""UPDATE {table} SET dataset = CASE dataset
            WHEN '_v17_acl' THEN 'SEC-D4' WHEN '_v17_poison' THEN 'SEC-D1'
            WHEN '_v17_mia' THEN 'SEC-D3' END
            WHERE dataset IN ('_v17_acl','_v17_poison') OR dataset='_v17_mia'""")
    # Signed profiles cannot be silently reapproved under a different identifier.
    op.execute("""UPDATE v13_profile_revisions SET state='RETIRED'
        WHERE dataset IN ('SEC-D1','SEC-D3','SEC-D4') AND state='APPROVED'
        AND NOT EXISTS (SELECT FROM v13_batches b JOIN v13_imports i ON i.id=b.import_id
            WHERE b.profile_revision_id=v13_profile_revisions.id AND NOT i.full_dual)""")


def downgrade():
    if op.get_bind().scalar(sa.text("""SELECT EXISTS(SELECT FROM v13_units
            WHERE dataset IN ('SEC-D1','SEC-D3','SEC-D4'))""")):
        raise RuntimeError("Restore the pre-conversion snapshot to retain the original numbering.")
