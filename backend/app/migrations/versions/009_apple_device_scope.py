"""Scope Apple Wallet registrations to the registering device.

Revision ID: 009_apple_device_scope
Revises: 008_auth_sessions
"""

import sqlalchemy as sa
from alembic import op

revision = "009_apple_device_scope"
down_revision = "008_auth_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("members", sa.Column("apple_device_id_hash", sa.String(64), nullable=True))
    op.create_index("ix_members_apple_device_id_hash", "members", ["apple_device_id_hash"])


def downgrade() -> None:
    op.drop_index("ix_members_apple_device_id_hash", table_name="members")
    op.drop_column("members", "apple_device_id_hash")
