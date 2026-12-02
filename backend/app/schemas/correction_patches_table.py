"""Durable copy of every correction patch (the serving authority when Redis is absent).

Before this table, the serving copy of a patch lived only in process memory unless Redis was reachable, so a
restart, a --reload or a second worker silently stopped serving a promoted patch while the feedback issue and the
repair proposal stayed "resolved" / "applied" in the database. Every write in CorrectionPatchLayer now lands here.
"""
from __future__ import annotations

from sqlalchemy import Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CorrectionPatchRecord(Base):
    __tablename__ = "correction_patches"

    patch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(256), nullable=False)
    attribute: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)   # CorrectionPatch.to_dict(), as JSON
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)  # ISO-8601 UTC, microseconds

    __table_args__ = (
        Index("idx_correction_patches_entity_attr", "entity_id", "attribute"),
        Index("idx_correction_patches_updated", "updated_at"),
    )
