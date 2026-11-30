"""Durable acknowledgement of an applied offline scanner event."""

import uuid

from sqlalchemy import ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class OfflineEventReceipt(Base):
    __tablename__ = "offline_event_receipts"

    scanner_id: Mapped[str] = mapped_column(
        String, ForeignKey("scanners.id", ondelete="CASCADE"), primary_key=True,
    )
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    payload_digest: Mapped[str] = mapped_column(String(64), nullable=False)
