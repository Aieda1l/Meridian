"""Scanner API tests using an explicitly enabled, disposable PostgreSQL and Redis."""

import asyncio
import hashlib
import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import bcrypt
import httpx
import pyotp
import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_factory, engine
from app.core.encryption import pgp_encrypt
from app.core.redis import redis
from app.models import (
    AdminEvent,
    CheckInMethod,
    HourWarning,
    Member,
    MemberRole,
    Scanner,
    Season,
    Session,
    SessionStatus,
)

pytestmark = pytest.mark.skipif(
    os.getenv("MERIDIAN_TEST_INTEGRATION") != "1",
    reason="requires disposable PostgreSQL and Redis services",
)


@pytest.mark.asyncio
async def test_qr_attendance_transitions_and_replay(monkeypatch):
    # Never seed a development or production database by accident.
    database_url = make_url(settings.DATABASE_URL)
    assert database_url.host in {"localhost", "127.0.0.1"}
    assert database_url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)

    from app.api.routers.scanner import _get_member_by_serial
    from app.main import app

    member_id = uuid.uuid4()
    season_id = uuid.uuid4()
    serial = str(uuid.uuid4())
    scanner_id = f"test-{uuid.uuid4()}"
    scanner_key = str(uuid.uuid4())
    now = datetime.now(UTC)
    while True:
        secret = pyotp.random_base32()
        totp = pyotp.TOTP(secret)
        first_code = totp.at(now)
        second_code = totp.at(now + timedelta(seconds=30))
        if first_code != second_code:
            break
    async with async_session_factory() as db:
        assert (await db.execute(select(Season).where(Season.is_active.is_(True)))).first() is None
        db.add_all([
            Season(
                id=season_id, name="Test season", start_date=now.date() - timedelta(days=1),
                end_date=now.date() + timedelta(days=1), is_active=True,
            ),
            Member(
                id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                password_hashed="unused-test-password", is_active=True,
                pass_serial=uuid.UUID(serial), totp_secret_encrypted=await pgp_encrypt(db, secret),
            ),
            Scanner(
                id=scanner_id, name="Test scanner",
                api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode(),
            ),
        ])
        await db.flush()
        db.add(Session(
            member_id=member_id, season_id=season_id, scanner_id=scanner_id,
            check_in_at=now - timedelta(minutes=10), check_in_method=CheckInMethod.qr,
            status=SessionStatus.open,
        ))
        await db.commit()

    headers = {"X-Scanner-Key": scanner_key}

    try:
        # Timeout processing may insert notifications referencing a member
        # while holding a session lock. A scanner's member lock must permit
        # the foreign key's KEY SHARE lock to avoid an inverted lock order.
        async with async_session_factory() as scanner_db, async_session_factory() as other_db:
            await _get_member_by_serial(scanner_db, serial)
            await other_db.execute(
                select(Member.id).where(Member.id == member_id).with_for_update(
                    read=True, key_share=True, nowait=True,
                )
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers,
        ) as client:
            first_scan = {"serial": serial, "method": "qr", "totp_code": first_code}
            invalid_scan = dict(first_scan, totp_code="invalid")
            assert (await client.post("/scanner/checkin", json=invalid_scan)).status_code == 401
            response = await client.post("/scanner/checkin", json=first_scan)
            assert response.status_code == 409
            responses = await asyncio.gather(
                client.post("/scanner/checkout", json=first_scan),
                client.post("/scanner/checkout", json=dict(first_scan, serial=serial.upper())),
            )
            assert sorted(response.status_code for response in responses) == [200, 401]
            response = next(response for response in responses if response.status_code == 200)
            assert response.json()["duration_minutes"] >= 10

            replay = dict(first_scan, serial=serial.upper())
            assert (await client.post("/scanner/checkin", json=replay)).status_code == 401

            second_scan = dict(first_scan, totp_code=second_code)
            assert (await client.post("/scanner/checkout", json=second_scan)).status_code == 404
            responses = await asyncio.gather(
                client.post("/scanner/checkin", json=second_scan),
                client.post("/scanner/checkin", json=dict(second_scan, serial=serial.upper())),
            )
            assert sorted(response.status_code for response in responses) == [200, 401]

        async with async_session_factory() as db:
            sessions = (await db.execute(select(Session).where(Session.member_id == member_id))).scalars().all()
            assert sorted(session.status.value for session in sessions) == ["closed", "open"]
            events = (await db.execute(select(AdminEvent).where(AdminEvent.target_id == member_id))).scalars().all()
            assert sorted(event.event_type for event in events) == ["scanner_checkin", "scanner_checkout"]
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(AdminEvent.target_id == member_id))
            await db.execute(delete(HourWarning).where(HourWarning.member_id == member_id))
            await db.execute(delete(Session).where(Session.member_id == member_id))
            await db.execute(delete(Member).where(Member.id == member_id))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(
            f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}",
            *(f"totp_used:{form}:{code}" for form in (serial, serial.upper()) for code in (first_code, second_code)),
        )
        await redis.aclose()
        await engine.dispose()
