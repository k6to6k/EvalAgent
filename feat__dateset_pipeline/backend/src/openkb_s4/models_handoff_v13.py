"""Index-only state for immutable process packages and real receipt evidence."""
from typing import Any

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .models import Record


class V13Handoff(Record):
    __tablename__ = "v13_handoffs"
    import_id: Mapped[str] = mapped_column(ForeignKey("v13_imports.id"), index=True)
    creator_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    snapshot_hash: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(30), default="EXPORTED_DEMO")
    manifest_ref: Mapped[dict[str, Any]] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("import_id", "snapshot_hash"),)


class V13Delivery(Record):
    __tablename__ = "v13_deliveries"
    handoff_id: Mapped[str] = mapped_column(ForeignKey("v13_handoffs.id"))
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    idempotency_key: Mapped[str] = mapped_column(String(160))
    payload_hash: Mapped[str] = mapped_column(String(64))
    evidence_ref: Mapped[dict[str, Any]] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("handoff_id", "idempotency_key"),)


class V13Receipt(Record):
    __tablename__ = "v13_s5_receipts"
    handoff_id: Mapped[str] = mapped_column(ForeignKey("v13_handoffs.id"))
    delivery_id: Mapped[str] = mapped_column(ForeignKey("v13_deliveries.id"))
    registered_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    receipt_id: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(30))
    payload_hash: Mapped[str] = mapped_column(String(64))
    payload_ref: Mapped[dict[str, Any]] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("handoff_id", "receipt_id"),)


class S5Policy(Record):
    __tablename__ = "s5_policies"
    admin_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    signer_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    corpus_ref: Mapped[dict[str, Any]] = mapped_column(JSON)
    public_key: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(160))


class S5Release(Record):
    __tablename__ = "s5_releases"
    handoff_id: Mapped[str] = mapped_column(ForeignKey("v13_handoffs.id"), unique=True)
    batch_id: Mapped[str] = mapped_column(String(160), unique=True)
    signer_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    policy_id: Mapped[str] = mapped_column(ForeignKey("s5_policies.id"))
    digest: Mapped[str] = mapped_column(String(64))
    signature: Mapped[str] = mapped_column(String(128))
    package: Mapped[dict[str, Any]] = mapped_column(JSON)


class S5Entry(Record):
    __tablename__ = "s5_entries"
    release_id: Mapped[str] = mapped_column(ForeignKey("s5_releases.id"), index=True)
    dataset: Mapped[str] = mapped_column(String(20), index=True)
    number: Mapped[str] = mapped_column(String(80), unique=True)
    question_hash: Mapped[str] = mapped_column(String(64), unique=True)
    gold_hash: Mapped[str] = mapped_column(String(64), index=True)
