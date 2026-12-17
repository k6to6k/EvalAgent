"""Native release ledger and frozen six-file snapshots."""
import sqlalchemy as sa
from alembic import op

revision = "0020_native_s5"
down_revision = "0019_carryover_v13"


def create(name, *fields):
    op.create_table(name, sa.Column("id", sa.String(36), primary_key=True),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), *fields)
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM pg_roles WHERE rolname='s4_app')")):
        op.execute(f"REVOKE UPDATE, DELETE ON {name} FROM s4_app")


def ref(name, table, **kwargs):
    return sa.Column(name, sa.String(36), sa.ForeignKey(table + ".id"), nullable=False, **kwargs)


def upgrade():
    create("s5_policies", ref("admin_id", "users"), ref("signer_id", "users"),
           sa.Column("public_key", sa.String(64), nullable=False),
           sa.Column("corpus_ref", sa.JSON, nullable=False), sa.Column("title", sa.String(160), nullable=False))
    create("s5_releases", ref("handoff_id", "v13_handoffs", unique=True),
           sa.Column("batch_id", sa.String(160), unique=True, nullable=False),
           ref("signer_id", "users"), ref("policy_id", "s5_policies"),
           sa.Column("digest", sa.String(64), nullable=False), sa.Column("signature", sa.String(128), nullable=False),
           sa.Column("package", sa.JSON, nullable=False))
    create("s5_entries", ref("release_id", "s5_releases", index=True),
           sa.Column("dataset", sa.String(20), index=True, nullable=False),
           sa.Column("number", sa.String(80), unique=True, nullable=False),
           sa.Column("question_hash", sa.String(64), unique=True, nullable=False),
           sa.Column("gold_hash", sa.String(64), index=True, nullable=False))


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM s5_policies)")):
        raise RuntimeError("Archive S5 records before downgrade")
    for table in ("s5_entries", "s5_releases", "s5_policies"):
        op.drop_table(table)
