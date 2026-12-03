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
from sqlalchemy.ext.asyncio import AsyncSession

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
    OfflineEventReceipt,
    QRReplay,
    QRReplayEpoch,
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
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://testserver", headers=headers,
        ) as client:
            first_scan = {"serial": serial, "method": "qr", "totp_code": first_code}
            invalid_scan = dict(first_scan, totp_code="invalid")
            assert (await client.post("/scanner/checkin", json=invalid_scan)).status_code == 401
            response = await client.post("/scanner/checkin", json=first_scan)
            assert response.status_code == 409

            # Exercise the migration window even on a long-lived test database.
            async with async_session_factory() as db:
                epoch = await db.get(QRReplayEpoch, True)
                original_epoch = epoch.offline_valid_from
                epoch.offline_valid_from = datetime.now(UTC) + timedelta(seconds=90)
                await db.commit()
            replay_key = f"totp_used:{serial}:{first_code}"
            try:
                await redis.set(replay_key, "1", ex=90)
                assert (await client.post("/scanner/checkout", json=first_scan)).status_code == 401
                await redis.delete(replay_key)

                async def fail_commit(_session):
                    raise RuntimeError("Synthetic attendance commit failure")

                with monkeypatch.context() as patch:
                    patch.setattr(AsyncSession, "commit", fail_commit)
                    assert (await client.post("/scanner/checkout", json=first_scan)).status_code == 500
                assert await redis.get(replay_key) is None
                async with async_session_factory() as db:
                    assert await db.scalar(select(QRReplay).where(QRReplay.member_id == member_id)) is None
                    assert (await db.scalar(select(Session).where(Session.member_id == member_id))).status == SessionStatus.open
            finally:
                async with async_session_factory() as db:
                    epoch = await db.get(QRReplayEpoch, True)
                    epoch.offline_valid_from = original_epoch
                    await db.commit()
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


@pytest.mark.asyncio
async def test_offline_qr_proof_and_shared_replay_history(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)
    from app.main import app

    now = datetime.now(UTC)
    historical = now - timedelta(days=2)
    member_ids = [uuid.uuid4(), uuid.uuid4()]
    serials = [uuid.uuid4(), uuid.uuid4()]
    seasons = [uuid.uuid4(), uuid.uuid4()]
    scanner_id, scanner_key = f"test-{uuid.uuid4()}", str(uuid.uuid4())
    # Avoid a chance collision among the three neighboring counters used by the test.
    while True:
        secret = pyotp.random_base32()
        totp = pyotp.TOTP(secret)
        if len({totp.at(now + timedelta(seconds=30 * i)) for i in range(-2, 4)}) == 6:
            break

    def event(index, action, timestamp, code):
        return {
            "event_id": str(uuid.uuid4()), "serial": str(serials[index]), "method": "qr",
            "action": action, "timestamp": timestamp.isoformat(), "totp_code": code,
        }

    async with async_session_factory() as db:
        assert (await db.execute(select(Season.id).where(Season.is_active.is_(True)))).first() is None
        epoch = await db.get(QRReplayEpoch, True)
        original_epoch = epoch.offline_valid_from
        epoch.offline_valid_from = now - timedelta(days=3)
        db.add_all([
            Season(id=seasons[0], name="Previous season", start_date=(now - timedelta(days=4)).date(),
                   end_date=historical.date(), is_active=False),
            Season(id=seasons[1], name="Current season", start_date=now.date(),
                   end_date=now.date() + timedelta(days=1), is_active=True),
            Scanner(id=scanner_id, name="Synthetic scanner",
                    api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode()),
        ])
        for member_id, serial in zip(member_ids, serials, strict=True):
            db.add(Member(id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                          password_hashed="unused-test-password", pass_serial=serial,
                          totp_secret_encrypted=await pgp_encrypt(db, secret)))
        await db.commit()

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"X-Scanner-Key": scanner_key},
        ) as client:
            async def flush(*events):
                response = await client.post("/scanner/flush-queue/v2", json={"events": events})
                assert response.status_code == 200, response.text
                return response.json()["acknowledged_event_ids"]

            # The scan has a valid season but predates the replay-history epoch.
            before_cutover = now - timedelta(days=4)
            assert await flush(event(0, "checkin", before_cutover, totp.at(before_cutover))) == []
            assert await flush(event(0, "checkin", historical, None)) == []
            assert await flush(event(0, "checkin", historical, "invalid")) == []
            older = event(0, "checkin", historical, totp.at(historical))
            assert await flush(older) == [older["event_id"]]
            assert await flush(older) == [older["event_id"]]

            current_time = datetime.now(UTC)
            code = totp.at(current_time)
            first = event(1, "checkin", current_time, code)
            duplicate = dict(first, event_id=str(uuid.uuid4()))
            acknowledgements = await asyncio.gather(flush(first), flush(duplicate))
            assert sum(map(len, acknowledgements)) == 1
            scan = {"serial": str(serials[1]), "method": "qr", "totp_code": code}
            # Offline uses have no Redis key, yet online replay is rejected.
            assert await redis.get(f"totp_used:{serials[1]}:{code}") is None
            assert (await client.post("/scanner/checkout", json=scan)).status_code == 401

            # A different valid code can close the session. Its durable use
            # still blocks offline reconciliation after the Redis key is gone.
            next_code = totp.at(current_time + timedelta(seconds=30))
            stale_key = f"totp_used:{serials[1]}:{next_code}"
            await redis.set(stale_key, "1", ex=90)
            try:
                result = await client.post("/scanner/checkout", json=dict(scan, totp_code=next_code))
            finally:
                await redis.delete(stale_key)
            assert result.status_code == 200, result.text
            replay = event(1, "checkin", datetime.now(UTC), next_code)
            assert await flush(replay) == []

        async with async_session_factory() as db:
            previous = (await db.execute(select(Session).where(Session.member_id == member_ids[0]))).scalar_one()
            assert previous.season_id == seasons[0]
            current = (await db.execute(select(Session).where(Session.member_id == member_ids[1]))).scalar_one()
            assert current.status == SessionStatus.closed and current.season_id == seasons[1]
            receipts = (await db.execute(select(OfflineEventReceipt).where(
                OfflineEventReceipt.scanner_id == scanner_id,
            ))).scalars().all()
            assert len(receipts) == 2
            history = (await db.execute(select(QRReplay).where(QRReplay.member_id.in_(member_ids)))).scalars().all()
            assert len(history) >= 3
    finally:
        async with async_session_factory() as db:
            epoch = await db.get(QRReplayEpoch, True)
            epoch.offline_valid_from = original_epoch
            await db.execute(delete(AdminEvent).where(
                (AdminEvent.target_id.in_(member_ids)) | (AdminEvent.detail["scanner_id"].astext == scanner_id),
            ))
            await db.execute(delete(HourWarning).where(HourWarning.member_id.in_(member_ids)))
            await db.execute(delete(OfflineEventReceipt).where(OfflineEventReceipt.scanner_id == scanner_id))
            await db.execute(delete(Session).where(Session.member_id.in_(member_ids)))
            await db.execute(delete(Member).where(Member.id.in_(member_ids)))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id.in_(seasons)))
            await db.commit()
        await redis.delete(f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}")
        await redis.aclose()
        await engine.dispose()
