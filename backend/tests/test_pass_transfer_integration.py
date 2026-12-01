"""Pass transfer lifecycle with isolated PostgreSQL and synthetic Wallet credentials."""

import asyncio
import hashlib
import hmac
import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import bcrypt
import httpx
import pyotp
import pytest
from fastapi import Depends, Request
from sqlalchemy import delete, or_, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory, engine, get_db
from app.core.encryption import pgp_encrypt
from app.core.redis import redis
from app.core.security import get_current_member, hash_email
from app.models import AdminEvent, HourWarning, Member, MemberRole, OfflineEventReceipt, Scanner, Season, Session
from app.models.member import DevicePlatform
from app.services.apple_pass import generate_nfc_payload

pytestmark = pytest.mark.skipif(
    os.getenv("MERIDIAN_TEST_INTEGRATION") != "1",
    reason="requires disposable PostgreSQL and Redis",
)


@pytest.mark.asyncio
async def test_pass_transfer_revokes_credentials_and_waiting_requests(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    from app.api.routers import passes
    from app.main import app

    member_id, admin_id, serial, season_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    scanner_id, scanner_key = f"test-{uuid.uuid4()}", str(uuid.uuid4())
    password = "synthetic-test-password"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    secret = pyotp.random_base32()
    apple_token = hmac.new(settings.NFC_HMAC_SECRET.encode(), secret.encode(), hashlib.sha256).hexdigest()
    now = datetime.now(UTC)
    old_event = {
        "event_id": str(uuid.uuid4()), "serial": str(serial), "method": "nfc", "action": "checkin",
        "nfc_payload": generate_nfc_payload(str(serial), secret),
        "timestamp": (now - timedelta(minutes=5)).isoformat(),
    }
    pending_event = dict(old_event, event_id=str(uuid.uuid4()), action="checkout", timestamp=now.isoformat())
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)
    async with async_session_factory() as db:
        assert (await db.execute(select(Season).where(Season.is_active.is_(True)))).first() is None
        db.add_all([
            Season(id=season_id, name="Transfer test season", is_active=True,
                   start_date=now.date() - timedelta(days=1), end_date=now.date() + timedelta(days=1)),
            Member(id=admin_id, member_number=admin_id.hex[:12], role=MemberRole.admin,
                   email_hash=hash_email(f"{admin_id}@example.test"), password_hashed=hashed),
            Member(id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                   email_hash=hash_email(f"{member_id}@example.test"), password_hashed=hashed,
                   pass_serial=serial, totp_secret_encrypted=await pgp_encrypt(db, secret),
                   pass_auth_token_hashed=bcrypt.hashpw(apple_token.encode(), bcrypt.gensalt(4)).decode(),
                   device_platform=DevicePlatform.ios, device_push_token="old-push-token",
                   device_fingerprint="old-device"),
            Scanner(id=scanner_id, name="Synthetic scanner", offline_cache_version=7,
                    api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode()),
        ])
        await db.commit()

    # Test routing and credential generation without contacting Wallet providers.
    issued = []
    def generate(**kwargs):
        issued.append(kwargs)
        return b"synthetic-pkpass"
    monkeypatch.setattr(passes, "generate_pkpass", generate)
    provider_started = asyncio.Event()
    provider_release = asyncio.Event()

    async def create_google_pass(**kwargs):
        if kwargs["pass_serial"] == str(serial):
            provider_started.set()
            await provider_release.wait()
        return {}

    monkeypatch.setattr(passes, "create_or_update_pass", create_google_pass)
    monkeypatch.setattr(passes, "generate_add_to_wallet_url", lambda **kwargs: "https://wallet.example.test/" + kwargs["pass_serial"])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.50", 12345))
    path = f"/members/{member_id}"
    qr_path = f"{path}/qr-code"
    download_path = f"/passes/download/{member_id}"
    android_path = "/passes/android/register"
    scanner_headers = {"X-Scanner-Key": scanner_key}
    used_qr_keys = []
    apple_headers = {"Authorization": f"ApplePass {apple_token}"}
    old_apple_path = f"/passes/register/old-device/pass.test/{serial}"
    paused = asyncio.Queue()
    release = asyncio.Event()

    async def pause_after_auth(request: Request, db: AsyncSession = Depends(get_db)):
        member = await get_current_member(request, db)
        if request.url.path in {qr_path, download_path, android_path}:
            await paused.put(request.url.path)
            await release.wait()
        return member

    def credentials(identity, fingerprint=None):
        return {"email": f"{identity}@example.test", "password": password, "device_fingerprint": fingerprint}

    def bearer(response):
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    async def fail_commit(_session):
        raise RuntimeError("Synthetic commit failure")

    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as admin,
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as client,
        ):
            admin_headers = bearer(await admin.post("/auth/login?client=admin", json=credentials(admin_id)))
            old_headers = bearer(await client.post("/auth/login?client=member", json=credentials(member_id, "old-device")))
            assert (await client.post("/auth/login?client=member", json=credentials(member_id))).status_code == 403
            assert (await client.get(qr_path, headers=old_headers)).json()["totp_secret"] == secret
            assert (await admin.get("/scanner/cache", headers=scanner_headers)).json()["cache_version"] == 7
            assert (await client.post(f"{path}/transfer-pass", headers=old_headers)).status_code == 403
            receipt = await client.post("/scanner/flush-queue/v2", headers=scanner_headers, json={"events": [old_event]})
            assert receipt.status_code == 200 and receipt.json()["acknowledged_event_ids"] == [old_event["event_id"]]
            async with async_session_factory() as db:
                original_session = await db.scalar(select(Session.id).where(Session.member_id == member_id))
                assert original_session is not None

            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", fail_commit)
                assert (await admin.post(f"{path}/transfer-pass", headers=admin_headers)).status_code == 500
            assert (await client.get(qr_path, headers=old_headers)).json()["serial"] == str(serial)
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                assert member.device_fingerprint == "old-device"
                assert member.device_push_token == "old-push-token"
                assert (await db.get(Scanner, scanner_id)).offline_cache_version == 7
                assert await db.scalar(select(AdminEvent).where(AdminEvent.target_id == member_id)) is None

            google_download = asyncio.create_task(client.get(download_path, headers={**old_headers, "User-Agent": "Android"}))
            tasks = []
            try:
                await asyncio.wait_for(provider_started.wait(), timeout=10)
                app.dependency_overrides[get_current_member] = pause_after_auth
                tasks = [asyncio.create_task(client.get(qr_path, headers=old_headers)),
                         asyncio.create_task(client.get(download_path, headers=old_headers)),
                         asyncio.create_task(client.post(android_path, headers=old_headers, json={"member_id": str(member_id), "push_token": "stale"}))]
                for _ in tasks:
                    await asyncio.wait_for(paused.get(), timeout=10)
                response = await asyncio.wait_for(admin.post(f"{path}/transfer-pass", headers=admin_headers), timeout=10)
                assert response.status_code == 204, response.text
            finally:
                release.set()
                provider_release.set()
                stale = await asyncio.gather(*tasks, google_download)
                app.dependency_overrides.pop(get_current_member, None)
            assert [response.status_code for response in stale] == [401, 401, 401, 401]
            assert not issued
            assert (await client.post("/auth/refresh?client=member", headers=old_headers)).status_code == 401
            assert (await client.post("/auth/login?client=member", json=credentials(member_id))).status_code == 403
            assert (await client.post(old_apple_path, headers=apple_headers, json={"pushToken": "old-push-token"})).status_code == 404
            assert (await client.delete(old_apple_path, headers=apple_headers)).status_code == 404
            assert (await client.get(f"/passes/latest/pass.test/{serial}", headers=apple_headers)).status_code == 404
            for scan in ({"method": "qr", "totp_code": pyotp.TOTP(secret).now()},
                         {"method": "nfc", "nfc_payload": generate_nfc_payload(str(serial), secret)}):
                assert (await client.post("/scanner/checkin", headers=scanner_headers,
                                          json={"serial": str(serial), **scan})).status_code == 404

            assert (await client.post("/scanner/heartbeat", headers=scanner_headers,
                                      json={"scanner_id": scanner_id, "cache_version": 7})).json()["cache_stale"]
            repeated = await client.post("/scanner/flush-queue/v2", headers=scanner_headers,
                                         json={"events": [old_event, pending_event]})
            assert repeated.status_code == 200
            assert repeated.json()["acknowledged_event_ids"] == [old_event["event_id"]]
            assert repeated.json()["processed"] == 0 and repeated.json()["errors"]
            new_headers = bearer(await client.post("/auth/login?client=member", json=credentials(member_id, "new-device")))
            assert (await client.post("/auth/login?client=member", json=credentials(member_id, "old-device"))).status_code == 403
            assert (await client.post("/auth/login?client=member", json=credentials(member_id, " "))).status_code == 403
            qr = await client.get(qr_path, headers=new_headers)
            assert qr.status_code == 200 and qr.headers["Cache-Control"] == "no-store"
            new_pass = qr.json()
            assert new_pass["serial"] != str(serial) and new_pass["totp_secret"] != secret
            cache = (await client.get("/scanner/cache", headers=scanner_headers)).json()
            assert cache["cache_version"] == 8
            cached_member = next(m for m in cache["members"] if m["id"] == str(member_id))
            assert cached_member["pass_serial"] == new_pass["serial"] and cached_member["has_open_session"]
            new_nfc = {"serial": new_pass["serial"], "method": "nfc",
                       "nfc_payload": generate_nfc_payload(new_pass["serial"], new_pass["totp_secret"])}
            checkout = await client.post("/scanner/checkout", headers=scanner_headers, json=new_nfc)
            assert checkout.status_code == 200 and checkout.json()["duration_minutes"] >= 5
            code = pyotp.TOTP(new_pass["totp_secret"]).now()
            used_qr_keys.append(f"totp_used:{new_pass['serial']}:{code}")
            checkin = await client.post("/scanner/checkin", headers=scanner_headers,
                                        json={"serial": new_pass["serial"], "method": "qr", "totp_code": code})
            assert checkin.status_code == 200, checkin.text
            google = await client.get(download_path, headers={**new_headers, "User-Agent": "Android"})
            assert google.status_code == 200 and google.headers["Cache-Control"] == "no-store"
            assert google.json()["add_to_wallet_url"].endswith(new_pass["serial"])
            downloaded = await client.get(download_path, headers=new_headers)
            assert downloaded.status_code == 200 and downloaded.content == b"synthetic-pkpass"
            assert issued[0]["auth_token"] != apple_token
            new_apple_path = f"/passes/register/new-device/pass.test/{new_pass['serial']}"
            assert (await client.post(new_apple_path, headers=apple_headers, json={"pushToken": "wrong"})).status_code == 401
            new_apple_headers = {"Authorization": f"ApplePass {issued[0]['auth_token']}"}
            registrations = await asyncio.gather(
                client.post(new_apple_path, headers=new_apple_headers, json={"pushToken": "apple"}),
                client.post(android_path, headers=new_headers, json={"member_id": str(member_id), "push_token": "android"}),
            )
            assert sorted(response.status_code for response in registrations) == [201, 409]
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                assert member.device_fingerprint == "new-device"
                assert member.device_push_token in {"apple", "android"}
                attendance = await db.get(Session, original_session)
                assert attendance.status.value == "closed" and attendance.duration_minutes >= 5
                assert await db.get(OfflineEventReceipt, (scanner_id, uuid.UUID(old_event["event_id"]))) is not None
                assert await db.get(OfflineEventReceipt, (scanner_id, uuid.UUID(pending_event["event_id"]))) is None
                events = (await db.execute(select(AdminEvent).where(AdminEvent.target_id == member_id))).scalars().all()
                assert sum(event.event_type == "pass_transfer_authorized" for event in events) == 1
    finally:
        app.dependency_overrides.pop(get_current_member, None)
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(or_(AdminEvent.actor_id.in_([admin_id, member_id]), AdminEvent.target_id == member_id)))
            await db.execute(delete(AdminEvent).where(AdminEvent.detail["scanner_id"].astext == scanner_id))
            await db.execute(delete(HourWarning).where(HourWarning.member_id == member_id))
            await db.execute(delete(Session).where(Session.member_id == member_id))
            await db.execute(delete(OfflineEventReceipt).where(OfflineEventReceipt.scanner_id == scanner_id))
            await db.execute(delete(Member).where(Member.id.in_([admin_id, member_id])))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}", *used_qr_keys)
        await redis.aclose()
        await engine.dispose()
