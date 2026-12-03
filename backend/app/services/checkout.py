"""Session checkout central utility."""

from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.member import Member
from app.models.session import Session, CheckOutMethod, SessionStatus
from app.services.audit import log_event
from app.services.notifications import create_notification, notify_all_admins

def calculate_duration_minutes(check_in_at: datetime, check_out_at: datetime) -> int:
    """Return the duration in whole minutes between two timestamps."""
    delta = (check_out_at - check_in_at).total_seconds()
    return max(int(delta // 60), 0)

def close_session(session: Session, method: CheckOutMethod, checkout_at: datetime, *, flag_reason: str | None = None) -> None:
    """Consistently transition an open session to closed status."""
    if session.status != SessionStatus.open:
        raise ValueError(
            f"Cannot close session {session.id}: status is {session.status!r}, expected 'open'"
        )
    # An already-expired geofence grace period is an attendance deadline,
    # including when a scanner or administrative action wins the row lock.
    if session.geofence_grace_deadline_at is not None and session.geofence_grace_deadline_at <= checkout_at:
        checkout_at = session.geofence_grace_deadline_at
        method = CheckOutMethod.geofence
        flag_reason = None
    session.check_out_at = checkout_at
    session.check_out_method = method
    session.status = SessionStatus.flagged if flag_reason else SessionStatus.closed
    session.flag_reason = flag_reason
    session.duration_minutes = calculate_duration_minutes(session.check_in_at, checkout_at)


async def record_geofence_checkout(db: AsyncSession, session: Session, *, source: str) -> None:
    """Record expiry consistently regardless of which checkout path closed the row."""
    if session.check_out_method != CheckOutMethod.geofence:
        return
    await log_event(db, event_type="geofence_checkout", actor_id=session.member_id,
                    detail={"session_id": str(session.id), "source": source})
    await create_notification(
        db, recipient_id=session.member_id, notification_type="geofence_checkout",
        title="Automatically Checked Out", body="You were checked out because you left the shop area.",
        related_session_id=session.id,
    )
    member = await db.get(Member, session.member_id)
    member_number = member.member_number if member else str(session.member_id)
    await notify_all_admins(
        db, notification_type="geofence_checkout", title="Geofence Auto-Checkout",
        body=f"Member {member_number} was automatically checked out for leaving the shop area.",
        detail={"member_id": str(session.member_id), "session_id": str(session.id)},
    )
