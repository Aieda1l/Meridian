"""Session lifecycle regressions against disposable PostgreSQL."""

import asyncio
import os
import uuid

import bcrypt
import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_factory, engine
from app.core.security import create_access_token, hash_email
from app.models import AdminEvent, Member, MemberRole

pytestmark = pytest.mark.skipif(
    os.getenv("MERIDIAN_TEST_INTEGRATION") != "1",
    reason="requires disposable PostgreSQL",
)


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
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            login = await client.post("/auth/login", json={"email": email, "password": password})
            assert login.status_code == 200
            original = client.cookies.get("refresh_token")
            assert original
            access = login.json()["access_token"]

            async def refresh(token):
                async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as peer:
                    return await peer.post("/auth/refresh", headers={"Cookie": f"refresh_token={token}"})

            rotations = await asyncio.gather(refresh(original), refresh(original))
            assert sorted(response.status_code for response in rotations) == [200, 401]
            current = next(response for response in rotations if response.status_code == 200)
            assert (await refresh(original)).status_code == 401
            rotated = current.cookies.get("refresh_token")
            assert rotated and rotated != original
            new_access = current.json()["access_token"]

            async def member_status(token):
                return (await client.get(f"/members/{member_id}", headers={"Authorization": f"Bearer {token}"})).status_code

            assert await member_status(access) == 200
            assert await member_status(new_access) == 200
            response = await client.post("/auth/logout", headers={"Authorization": f"Bearer {new_access}"})
            assert response.status_code == 204
            assert (await refresh(rotated)).status_code == 401
            assert await member_status(access) == 401
            assert await member_status(new_access) == 401
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(Member).where(Member.id == member_id))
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
            httpx.AsyncClient(transport=transport, base_url="https://testserver") as client,
            httpx.AsyncClient(transport=transport, base_url="https://testserver") as admin,
        ):
            member_access = bearer(await client.post("/auth/login?client=member", json=credentials(mentor_id)))
            admin_access = bearer(await client.post("/auth/login?client=admin", json=credentials(mentor_id)))
            member_cookie = client.cookies.get("refresh_token")
            admin_cookie = client.cookies.get("refresh_token_admin")
            assert member_cookie and admin_cookie and member_cookie != admin_cookie

            wrong_cookie = await admin.post("/auth/refresh?client=admin", headers={"Cookie": f"refresh_token_admin={member_cookie}"})
            assert wrong_cookie.status_code == 401
            assert (await client.post("/auth/refresh?client=admin")).status_code == 200
            assert (await client.post("/auth/logout?client=admin")).status_code == 204
            assert client.cookies.get("refresh_token_admin") is None
            assert client.cookies.get("refresh_token") == member_cookie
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
