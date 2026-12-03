"""Persist the session-specific geofence grace deadline.

Revision ID: 011_geofence_grace_deadline
Revises: 010_qr_replay_history
"""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "011_geofence_grace_deadline"
down_revision = "010_qr_replay_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("geofence_grace_deadline_at", sa.DateTime(timezone=True)))
    op.add_column("sessions", sa.Column("geofence_last_observed_at", sa.DateTime(timezone=True)))
    # Older workers did not persist the chosen grace duration. Reconstruct
    # deadlines for active exits from the configuration at migration time.
    seconds = settings.GEOFENCE_GRACE_PERIOD_SECONDS
    op.execute(
        "UPDATE sessions SET geofence_grace_deadline_at = geofence_exit_at "
        f"+ interval '{seconds} seconds', geofence_last_observed_at = geofence_exit_at "
        "WHERE status = 'open' AND geofence_exit_at IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("sessions", "geofence_last_observed_at")
    op.drop_column("sessions", "geofence_grace_deadline_at")
