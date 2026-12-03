"""NFC payload and TOTP code validation for scanner check-ins."""
from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pyotp
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.encryption import pgp_decrypt
from app.models.qr_replay import QRReplay, QRReplayEpoch


async def validate_nfc_payload(
    pass_serial: str,
    nfc_payload: str,
    member_totp_secret_encrypted: bytes,
    db: AsyncSession,
) -> bool:
    """Validate NFC payload HMAC signature.

    The NFC payload format is:
    frcattend://checkin?serial={serial}&payload={hmac_hex}

    We recompute the HMAC using the global NFC_HMAC_SECRET and the member's
    TOTP secret (used as the per-member component) and compare.
    """
    # Parse payload using proper URL parsing
    try:
        parsed = urlparse(nfc_payload)
        if parsed.scheme != "frcattend" or parsed.netloc != "checkin" or parsed.path or parsed.fragment:
            return False
        params = parse_qs(parsed.query, keep_blank_values=True)
        if params.get("serial") != [pass_serial]:
            return False
        hmac_values = params.get("payload")
        if not hmac_values or len(hmac_values) != 1:
            return False
        received_hmac = hmac_values[0]
        # HMAC-SHA256 produces a 64-character hex digest
        if len(received_hmac) != 64 or not received_hmac.isascii():
            return False
    except ValueError:
        return False

    # Decrypt member's TOTP secret to use as per-member component
    member_secret = await pgp_decrypt(db, member_totp_secret_encrypted)

    expected = hmac.new(
        settings.NFC_HMAC_SECRET.encode(),
        f"{pass_serial}:{member_secret}".encode(),
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(received_hmac, expected)


def matching_totp_steps(code: str, secret: str, at: datetime) -> list[int]:
    """Return all matching RFC 6238 counters within one step of scan time."""
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return []
    totp = pyotp.TOTP(secret)
    step = totp.timecode(at)
    return [
        candidate for candidate in range(max(0, step - 1), step + 2)
        if hmac.compare_digest(totp.generate_otp(candidate), code)
    ]


async def validate_durable_totp(
    code: str,
    member_totp_secret_encrypted: bytes,
    db: AsyncSession,
    member_id: uuid.UUID,
    pass_serial: uuid.UUID,
    at: datetime,
    *,
    historical: bool,
    consume: bool,
    redis_client: Redis | None = None,
) -> bool:
    """Check or reserve counters in the attendance transaction under the member lock."""
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return False
    epoch = await db.get(QRReplayEpoch, True)
    if epoch is None:
        return False
    if at < epoch.offline_valid_from:
        if historical or redis_client is None:
            return False
        # Old workers are stopped at cutover. Their existing reservations
        # must expire, but every new use belongs to the database transaction.
        if await redis_client.get(f"totp_used:{pass_serial}:{code}"):
            return False

    secret = await pgp_decrypt(db, member_totp_secret_encrypted)
    steps = matching_totp_steps(code, secret, at)
    if not steps:
        return False

    used = await db.execute(select(QRReplay.time_step).where(
        QRReplay.member_id == member_id,
        QRReplay.pass_serial == pass_serial,
        QRReplay.time_step.in_(steps),
    ).limit(1))
    if used.scalar_one_or_none() is not None:
        return False

    if consume:
        # A six-digit collision within the drift window is ambiguous. Reserve
        # every matching counter so the same proof cannot be reattributed.
        reserved = await db.execute(insert(QRReplay).values([
            {"member_id": member_id, "pass_serial": pass_serial, "time_step": step}
            for step in steps
        ]).on_conflict_do_nothing().returning(QRReplay.time_step))
        return len(reserved.scalars().all()) == len(steps)
    return True
