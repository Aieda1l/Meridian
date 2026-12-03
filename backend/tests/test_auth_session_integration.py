"""Session lifecycle regressions against disposable PostgreSQL."""

import asyncio
import hashlib
import hmac
import os
import uuid

import bcrypt
import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from jose import JWTError, jwt
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory, engine
from app.core.security import _session_signing_key, create_access_token, hash_email
from app.models import AdminEvent, Member, MemberRole

pytestmark = pytest.mark.skipif(
    os.getenv("MERIDIAN_TEST_INTEGRATION") != "1",
    reason="requires disposable PostgreSQL",
)


def test_session_signing_key_is_domain_separated():
    expected = HKDF(
        algorithm=hashes.SHA256(), length=32,
        salt=b"meridian/auth-session/extract/v2",
        info=b"meridian/auth-session/signing/v2",
    ).derive(settings.JWT_SECRET.encode())
    assert _session_signing_key() == expected
    for value in ("meridian/auth-session/v1", "meridian/auth-session/extract/v2", "meridian/auth-session/signing/v2", " Test@Example.Test "):
        legacy_hash = hmac.digest(settings.JWT_SECRET.encode(), value.strip().lower().encode(), hashlib.sha256)
        assert hash_email(value) == legacy_hash.hex()
        assert expected != legacy_hash


@pytest.mark.asyncio
async def test_startup_requires_auth_session_schema():
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"}
    assert url.database == "meridian_test"

    from app.main import _verify_auth_session_schema, _verify_pass_replay_schema, _verify_geofence_schema

    try:
        async with async_session_factory() as db:
            await _verify_auth_session_schema(db)
            # Hide application tables for this transaction without altering data.
            await db.execute(text("SET LOCAL search_path TO pg_catalog"))
            with pytest.raises(RuntimeError, match="apply Alembic migrations"):
                await _verify_auth_session_schema(db)
            await db.rollback()
            await _verify_auth_session_schema(db)
            await _verify_pass_replay_schema(db)
            await db.execute(text("SET LOCAL search_path TO pg_catalog"))
            with pytest.raises(RuntimeError, match="apply Alembic migrations"):
                await _verify_pass_replay_schema(db)
            await db.rollback()
            await _verify_pass_replay_schema(db)
            await _verify_geofence_schema(db)
            await db.execute(text("SET LOCAL search_path TO pg_catalog"))
            with pytest.raises(RuntimeError, match="apply Alembic migrations"):
                await _verify_geofence_schema(db)
            await db.rollback()
            await _verify_geofence_schema(db)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_rotation_and_logout():
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"}
    assert url.database == "meridian_test"

    from app.main import app

    member_id = uuid.uuid4()
    email = f"{member_id}@example.test"
    password = "synthetic-test-password"
    async with async_session_factory() as db:
        db.add(Member(
            id=member_id, member_number=member_id.hex[:12],
            email_hash=hash_email(email), role=MemberRole.mentor,
            password_hashed=bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode(),
        ))
        await db.commit()

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as client:
            login = await client.post("/auth/login", json={"email": email, "password": password})
            assert login.status_code == 200
            original = client.cookies.get("meridian_refresh_member_v2")
            assert original
            access = login.json()["access_token"]

            # A cached pre-upgrade bundle cannot obtain or clear versioned credentials,
            # even though its browser automatically sends the new cookie.
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as legacy:
                cookie = {"Cookie": f"meridian_refresh_member_v2={original}"}
                for path in ("/auth/refresh", "/auth/logout?client=member"):
                    rejected = await legacy.post(path, headers=cookie)
                    assert rejected.status_code == 403
                    assert "set-cookie" not in rejected.headers
                rejected = await legacy.post("/auth/login", headers=cookie, json={"email": email, "password": password})
                assert rejected.status_code == 403
                assert "set-cookie" not in rejected.headers
                assert (await legacy.get(f"/members/{member_id}", headers={"Authorization": f"Bearer {access}"})).status_code == 200
                rejected = await legacy.post("/auth/refresh", headers={"X-Meridian-Auth-Version": "2", "Cookie": f"refresh_token={original}"})
                assert rejected.status_code == 401

            async def refresh(token):
                async with httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as peer:
                    return await peer.post("/auth/refresh", headers={"Cookie": f"meridian_refresh_member_v2={token}"})

            rotations = await asyncio.gather(refresh(original), refresh(original))
            assert sorted(response.status_code for response in rotations) == [200, 401]
            current = next(response for response in rotations if response.status_code == 200)
            assert (await refresh(original)).status_code == 401
            rotated = current.cookies.get("meridian_refresh_member_v2")
            assert rotated and rotated != original
            new_access = current.json()["access_token"]

            async def member_status(token):
                return (await client.get(f"/members/{member_id}", headers={"Authorization": f"Bearer {token}"})).status_code

            assert await member_status(access) == 200
            assert await member_status(new_access) == 200

            # The stateless backend uses JWT_SECRET directly. A rollback cannot
            # validate tokens minted by the session-aware signing namespace.
            for issued in (original, rotated, access, new_access):
                with pytest.raises(JWTError):
                    jwt.decode(issued, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])

            async with httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as stale:
                old_cookie = {"Cookie": f"meridian_refresh_member_v2={original}"}
                assert (await stale.post("/auth/logout?client=member", headers=old_cookie)).status_code == 204
                assert await member_status(new_access) == 200

                # A successful login with the old cookie must not revoke the
                # session whose refresh credential has already rotated.
                new_login = await stale.post(
                    "/auth/login?client=member", headers=old_cookie,
                    json={"email": email, "password": password},
                )
                assert new_login.status_code == 200
                assert await member_status(new_access) == 200
                assert (await stale.post("/auth/logout?client=member")).status_code == 204

            response = await client.post("/auth/logout", headers={"Authorization": f"Bearer {new_access}"})
            assert response.status_code == 204
            assert (await refresh(rotated)).status_code == 401
            assert await member_status(access) == 401
            assert await member_status(new_access) == 401
            # Revocation and migration rollback cannot restore the old signature.
            with pytest.raises(JWTError):
                jwt.decode(rotated, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(Member).where(Member.id == member_id))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_member_revocation_commit_and_concurrency(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"}
    assert url.database == "meridian_test"

    from app.main import app

    member_id, admin_id = uuid.uuid4(), uuid.uuid4()
    password = "synthetic-test-password"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    async with async_session_factory() as db:
        for identity, role in [(member_id, MemberRole.mentor), (admin_id, MemberRole.admin)]:
            db.add(Member(
                id=identity, member_number=identity.hex[:12], role=role,
                email_hash=hash_email(f"{identity}@example.test"), password_hashed=hashed,
            ))
        await db.commit()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.20", 12345))
    path = f"/members/{member_id}"

    def credentials(identity):
        return {"email": f"{identity}@example.test", "password": password}

    def bearer(response):
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    async def fail_commit(_session):
        raise RuntimeError("Synthetic commit failure")

    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as member,
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as admin,
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as peer,
        ):
            member_headers = bearer(await member.post("/auth/login?client=admin", json=credentials(member_id)))
            admin_headers = bearer(await admin.post("/auth/login?client=admin", json=credentials(admin_id)))

            for method, body in [("PATCH", {"is_active": False}), ("DELETE", None)]:
                with monkeypatch.context() as patch:
                    patch.setattr(AsyncSession, "commit", fail_commit)
                    failed = await admin.request(method, path, headers=admin_headers, json=body)
                assert failed.status_code == 500
                assert (await member.get(path, headers=member_headers)).status_code == 200
                async with async_session_factory() as db:
                    assert await db.scalar(select(AdminEvent).where(AdminEvent.target_id == member_id)) is None

            deactivation, login = await asyncio.gather(
                admin.patch(path, headers=admin_headers, json={"is_active": False}),
                peer.post("/auth/login?client=admin", json=credentials(member_id)),
            )
            assert deactivation.status_code == 200
            assert login.status_code in (200, 401)
            if login.status_code == 200:
                assert (await peer.get(path, headers=bearer(login))).status_code == 401
            assert (await member.get(path, headers=member_headers)).status_code == 401

            assert (await admin.patch(path, headers=admin_headers, json={"is_active": True})).status_code == 200
            member_headers = bearer(await member.post("/auth/login?client=admin", json=credentials(member_id)))
            deletion, rotation = await asyncio.gather(
                admin.delete(path, headers=admin_headers),
                member.post("/auth/refresh?client=admin", headers=member_headers),
            )
            assert deletion.status_code == 204
            assert rotation.status_code in (200, 401)
            if rotation.status_code == 200:
                assert (await member.get(path, headers=bearer(rotation))).status_code == 401
            assert (await member.get(path, headers=member_headers)).status_code == 401
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(AdminEvent.actor_id == admin_id))
            await db.execute(delete(Member).where(Member.id.in_([member_id, admin_id])))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_client_isolation_and_role_revocation():
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"}
    assert url.database == "meridian_test"

    from app.main import app

    mentor_id, admin_id = uuid.uuid4(), uuid.uuid4()
    password = "synthetic-test-password"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    async with async_session_factory() as db:
        for member_id, role in [(mentor_id, MemberRole.mentor), (admin_id, MemberRole.admin)]:
            db.add(Member(
                id=member_id, member_number=member_id.hex[:12], role=role,
                email_hash=hash_email(f"{member_id}@example.test"), password_hashed=hashed,
            ))
        await db.commit()

    def credentials(member_id):
        return {"email": f"{member_id}@example.test", "password": password}

    def bearer(response):
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    transport = httpx.ASGITransport(app=app, client=("192.0.2.10", 12345))
    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as client,
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as admin,
        ):
            member_access = bearer(await client.post("/auth/login?client=member", json=credentials(mentor_id)))
            admin_access = bearer(await client.post("/auth/login?client=admin", json=credentials(mentor_id)))
            member_cookie = client.cookies.get("meridian_refresh_member_v2")
            admin_cookie = client.cookies.get("meridian_refresh_admin_v2")
            assert member_cookie and admin_cookie and member_cookie != admin_cookie

            wrong_cookie = await admin.post("/auth/refresh?client=admin", headers={"Cookie": f"meridian_refresh_admin_v2={member_cookie}"})
            assert wrong_cookie.status_code == 401
            assert (await client.post("/auth/refresh?client=admin")).status_code == 200
            assert (await client.post("/auth/logout?client=admin")).status_code == 204
            assert client.cookies.get("meridian_refresh_admin_v2") is None
            assert client.cookies.get("meridian_refresh_member_v2") == member_cookie
            assert (await client.get(f"/members/{mentor_id}", headers=admin_access)).status_code == 401
            assert (await client.get(f"/members/{mentor_id}", headers=member_access)).status_code == 200

            legacy = create_access_token(str(mentor_id), "mentor")
            assert (await client.get(f"/members/{mentor_id}", headers={"Authorization": f"Bearer {legacy}"})).status_code == 401

            privileged = bearer(await admin.post("/auth/login?client=admin", json=credentials(admin_id)))
            for role in ("student", "mentor"):
                result = await admin.patch(f"/members/{mentor_id}", headers=privileged, json={"role": role})
                assert result.status_code == 200, result.text
                if role == "student":
                    rejected = await client.post("/auth/login?client=admin", json=credentials(mentor_id))
                    assert rejected.status_code == 403
            assert (await client.get(f"/members/{mentor_id}", headers=member_access)).status_code == 401
            assert (await client.post("/auth/refresh?client=member")).status_code == 401

            new_member = bearer(await client.post("/auth/login?client=member", json=credentials(mentor_id)))
            replacement = bearer(await client.post("/auth/login?client=member", json=credentials(mentor_id)))
            replacement_cookie = client.cookies.get("meridian_refresh_member_v2")
            assert (await client.post("/auth/refresh?client=member", headers=new_member)).status_code == 409
            assert (await client.post("/auth/logout?client=member", headers=new_member)).status_code == 409
            assert client.cookies.get("meridian_refresh_member_v2") == replacement_cookie
            assert (await client.get(f"/members/{mentor_id}", headers=new_member)).status_code == 401
            assert (await client.get(f"/members/{mentor_id}", headers=replacement)).status_code == 200
            for active in (False, True):
                result = await admin.patch(f"/members/{mentor_id}", headers=privileged, json={"is_active": active})
                assert result.status_code == 200, result.text
            assert (await client.get(f"/members/{mentor_id}", headers=replacement)).status_code == 401
            assert (await client.post("/auth/refresh?client=member")).status_code == 401
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(AdminEvent.actor_id == admin_id))
            await db.execute(delete(Member).where(Member.id.in_([mentor_id, admin_id])))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_logout_commit_and_refresh_race(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"}
    assert url.database == "meridian_test"

    from app.core.security import decode_token
    from app.main import app

    member_id = uuid.uuid4()
    email = f"{member_id}@example.test"
    password = "synthetic-test-password"
    async with async_session_factory() as db:
        db.add(Member(
            id=member_id, member_number=member_id.hex[:12],
            email_hash=hash_email(email), role=MemberRole.mentor,
            password_hashed=bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode(),
        ))
        await db.commit()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.30", 12345))
    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as client,
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as peer,
        ):
            login = await client.post("/auth/login?client=admin", json={"email": email, "password": password})
            assert login.status_code == 200
            access = login.json()["access_token"]
            path = f"/members/{member_id}"
            payload = decode_token(access)
            expired = create_access_token(str(member_id), "mentor", extra={"sid": payload["sid"], "exp": 1})
            expired_headers = {"Authorization": f"Bearer {expired}"}
            assert (await client.get(path, headers=expired_headers)).status_code == 401
            rotated = await client.post("/auth/refresh?client=admin", headers=expired_headers)
            assert rotated.status_code == 200
            access_headers = {"Authorization": f"Bearer {rotated.json()['access_token']}"}
            cookie = client.cookies.get("meridian_refresh_admin_v2")
            assert cookie

            async def fail_commit(_session):
                raise RuntimeError("Synthetic commit failure")

            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", fail_commit)
                failed = await client.post("/auth/logout?client=admin", headers=access_headers)
            assert failed.status_code == 500
            assert client.cookies.get("meridian_refresh_admin_v2") == cookie
            assert (await client.get(path, headers=access_headers)).status_code == 200

            # An expired bearer alone must not authorize session revocation.
            assert (await peer.post("/auth/logout?client=admin", headers=expired_headers)).status_code == 204
            assert (await client.get(path, headers=access_headers)).status_code == 200

            # Model both possible row-lock orderings with the same captured cookie,
            # then exercise the actual concurrent requests. Refresh-first must
            # revoke the rotated session even when the logout bearer has expired.
            for order in ("refresh-first", "logout-first", "concurrent"):
                if order != "refresh-first":
                    login = await client.post("/auth/login?client=admin", json={"email": email, "password": password})
                    assert login.status_code == 200
                    access = login.json()["access_token"]
                    access_headers = {"Authorization": f"Bearer {access}"}
                    cookie = client.cookies.get("meridian_refresh_admin_v2")
                    assert cookie
                    payload = decode_token(access)
                    expired = create_access_token(str(member_id), "mentor", extra={"sid": payload["sid"], "exp": 1})
                    expired_headers = {"Authorization": f"Bearer {expired}"}
                captured_headers = {**expired_headers, "Cookie": f"meridian_refresh_admin_v2={cookie}"}
                if order == "refresh-first":
                    refresh = await peer.post("/auth/refresh?client=admin", headers=captured_headers)
                    assert refresh.status_code == 200
                    logout = await client.post("/auth/logout?client=admin", headers=captured_headers)
                elif order == "logout-first":
                    logout = await client.post("/auth/logout?client=admin", headers=captured_headers)
                    refresh = await peer.post("/auth/refresh?client=admin", headers=captured_headers)
                    assert refresh.status_code == 401
                else:
                    refresh, logout = await asyncio.gather(
                        peer.post("/auth/refresh?client=admin", headers=captured_headers),
                        client.post("/auth/logout?client=admin", headers=captured_headers),
                    )
                assert logout.status_code == 204
                assert refresh.status_code in (200, 401)
                assert (await client.get(path, headers=access_headers)).status_code == 401
                if refresh.status_code == 200:
                    refreshed_headers = {"Authorization": f"Bearer {refresh.json()['access_token']}"}
                    assert (await peer.get(path, headers=refreshed_headers)).status_code == 401
                    assert (await peer.post("/auth/refresh?client=admin", headers=refreshed_headers)).status_code == 401
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(Member).where(Member.id == member_id))
            await db.commit()
        await engine.dispose()
