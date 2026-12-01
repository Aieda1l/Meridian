"""Persist QR replay history across online and offline attendance.

Revision ID: 010_qr_replay_history
Revises: 009_apple_device_scope
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "010_qr_replay_history"
down_revision = "009_apple_device_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scanner_qr_replays",
        sa.Column("member_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("pass_serial", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("time_step", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["member_id"], ["members.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("member_id", "pass_serial", "time_step"),
    )
    op.create_table(
        "scanner_qr_replay_epoch",
        sa.Column("singleton", sa.Boolean(), nullable=False),
        sa.Column("offline_valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("singleton", name="ck_scanner_qr_replay_epoch_singleton"),
        sa.PrimaryKeyConstraint("singleton"),
    )
    # Pre-upgrade online uses were not recorded durably. Allow the entire old
    # TOTP acceptance window to expire before historical QR reconciliation.
    op.execute("INSERT INTO scanner_qr_replay_epoch VALUES (true, now() + interval '90 seconds')")


def downgrade() -> None:
    op.drop_table("scanner_qr_replay_epoch")
    op.drop_table("scanner_qr_replays")
