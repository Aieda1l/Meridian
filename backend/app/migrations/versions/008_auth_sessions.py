"""Persist authentication sessions and refresh rotation state.

Revision ID: 008_auth_sessions
Revises: 007_offline_event_receipts
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "008_auth_sessions"
down_revision = "007_offline_event_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("member_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("client", sa.String(6), nullable=False),
        sa.Column("refresh_jti", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["member_id"], ["members.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_auth_sessions_member_id", "auth_sessions", ["member_id"])


def downgrade() -> None:
    op.drop_index("ix_auth_sessions_member_id", table_name="auth_sessions")
    op.drop_table("auth_sessions")
