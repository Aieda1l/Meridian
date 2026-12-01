"""Durable replay history for online and offline scanner QR codes."""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class QRReplay(Base):
    __tablename__ = "scanner_qr_replays"

    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("members.id", ondelete="CASCADE"), primary_key=True,
    )
    pass_serial: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    time_step: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class QRReplayEpoch(Base):
    __tablename__ = "scanner_qr_replay_epoch"
    __table_args__ = (CheckConstraint("singleton", name="ck_scanner_qr_replay_epoch_singleton"),)

    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    offline_valid_from: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
