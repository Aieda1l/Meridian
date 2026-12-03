"""Background auto-timeout and geofence grace-period service."""

import logging
from datetime import datetime, timedelta, timezone
from typing import List

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.session import CheckOutMethod, Session, SessionStatus
from app.services.checkout import close_session, record_geofence_checkout
from app.services.notifications import create_notification

logger = logging.getLogger("meridian.autotimeout")

async def run_auto_timeout(db: AsyncSession) -> List[str]:
    """Close eligible sessions under transaction-scoped PostgreSQL row locks.

    The caller commits before acknowledging completion. Concurrent workers skip
    locked sessions and retry them on a subsequent run.
    """
    now = datetime.now(timezone.utc)
    closed_ids: List[str] = []

    try:
        # ── 1. Auto-timeout: open sessions older than 12 hours ────────────────
        cutoff = now - timedelta(hours=12)
        result = await db.execute(
            select(Session.id).where(
                and_(
                    Session.status == SessionStatus.open,
                    Session.check_in_at <= cutoff,
                    or_(Session.geofence_grace_deadline_at.is_(None), Session.geofence_grace_deadline_at > now),
                )
            )
        )
        stale_session_ids = result.scalars().all()

        for sid in stale_session_ids:
            # Skip sessions held by attendance writers. Offline batches keep
            # multiple session locks until commit and may visit them in a
            # different order. The next timeout run retries skipped sessions.
            res = await db.execute(
                select(Session)
                .where(Session.id == sid, Session.status == SessionStatus.open,
                       Session.check_in_at <= cutoff,
                       or_(Session.geofence_grace_deadline_at.is_(None), Session.geofence_grace_deadline_at > now))
                .with_for_update(skip_locked=True)
            )
            locked_session = res.scalar_one_or_none()
            if locked_session:
                close_session(locked_session, CheckOutMethod.auto_timeout, now, flag_reason="auto_timeout")
                closed_ids.append(str(locked_session.id))

                await create_notification(
                    db,
                    recipient_id=locked_session.member_id,
                    notification_type="auto_timeout",
                    title="Session Timed Out",
                    body="Your session was automatically closed after 12 hours of inactivity.",
                    related_session_id=locked_session.id,
                )

        # ── 2. Geofence grace period expiry ───────────────────────────────────
        geo_result = await db.execute(
            select(Session.id).where(
                Session.status == SessionStatus.open,
                Session.geofence_grace_deadline_at <= now,
            )
        )
        for sid in geo_result.scalars().all():
            # Recheck the persisted deadline under the same row lock used by
            # exit, return and checkout. Redis grace keys are not authoritative.
            res = await db.execute(
                select(Session)
                .where(
                    Session.id == sid,
                    Session.status == SessionStatus.open,
                    Session.geofence_grace_deadline_at <= now,
                )
                .with_for_update(skip_locked=True)
            )
            locked_session = res.scalar_one_or_none()
            if locked_session is None:
                continue

            close_session(locked_session, CheckOutMethod.geofence, locked_session.geofence_grace_deadline_at)
            closed_ids.append(str(locked_session.id))

            await record_geofence_checkout(db, locked_session, source="auto_timeout")

        if closed_ids:
            logger.info("Auto-timeout closed %d session(s): %s", len(closed_ids), closed_ids)

    except Exception:
        logger.exception("Auto-timeout execution error")
        raise

    return closed_ids
