"""Record durable offline scan acknowledgements.

Revision ID: 007_offline_event_receipts
Revises: 006_unique_open_session
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "007_offline_event_receipts"
down_revision = "006_unique_open_session"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "offline_event_receipts",
        sa.Column("scanner_id", sa.String(), nullable=False),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("payload_digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["scanner_id"], ["scanners.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("scanner_id", "event_id"),
    )


def downgrade() -> None:
    op.drop_table("offline_event_receipts")
