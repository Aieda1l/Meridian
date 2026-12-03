import base64
import json
import uuid

import httpx
import pytest

from scanner.src.api_client import ApiClient
from scanner.src.config import ScannerConfig
from scanner.src.exceptions import ApiError


def test_old_backend_cannot_receive_new_queue_payload():
    requests = []

    def old_backend(request):
        requests.append(request.url.path)
        return httpx.Response(404)

    client = ApiClient(ScannerConfig(
        api_base_url="http://127.0.0.1:18999", api_key="synthetic-test-key",
    ))
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(old_backend))
    try:
        with pytest.raises(ApiError):
            client.flush_queue([{"event_id": "synthetic"}])
        assert requests == ["/scanner/flush-queue/v2"]
    finally:
        client.close()


@pytest.mark.parametrize("profile_status", [200, 401, 503])
def test_settings_identity_comes_from_authenticated_profile_and_session_is_revoked(profile_status):
    member_id = str(uuid.uuid4())
    payload = base64.urlsafe_b64encode(json.dumps({"sub": member_id, "role": "admin"}).encode()).decode().rstrip("=")
    token = f"synthetic.{payload}.signature"
    requests = []

    def backend(request):
        requests.append(request.url.path)
        if request.url.path == "/auth/login":
            assert request.url.params["client"] == "admin"
            assert request.headers["X-Meridian-Auth-Version"] == "2"
            return httpx.Response(200, json={"access_token": token}, headers={"Set-Cookie": "test_refresh=synthetic; Path=/"})
        assert request.headers["Authorization"] == f"Bearer {token}"
        if request.url.path == f"/members/{member_id}":
            return httpx.Response(profile_status, json={"id": member_id, "role": "mentor", "is_active": True})
        assert request.url.path == "/auth/logout"
        assert request.url.params["client"] == "admin"
        assert request.headers["X-Meridian-Auth-Version"] == "2"
        return httpx.Response(204)

    client = ApiClient(ScannerConfig(api_base_url="http://127.0.0.1:18999", api_key="synthetic-test-key"))
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(backend))
    try:
        if profile_status == 200:
            assert client.admin_login("synthetic@example.test", "synthetic-password") == {"id": member_id, "role": "mentor"}
        else:
            with pytest.raises(ApiError) as error:
                client.admin_login("synthetic@example.test", "synthetic-password")
            assert error.value.status_code == profile_status
        assert requests == ["/auth/login", f"/members/{member_id}", "/auth/logout"]
        assert not client._client.cookies
    finally:
        client.close()


def test_malformed_admin_login_response_clears_cookies_and_attempts_logout():
    requests = []

    def backend(request):
        requests.append(request.url.path)
        if request.url.path == "/auth/login":
            return httpx.Response(200, content=b"invalid json", headers={"Set-Cookie": "test_refresh=synthetic; Path=/"})
        assert request.url.path == "/auth/logout"
        assert "Authorization" not in request.headers
        return httpx.Response(204)

    client = ApiClient(ScannerConfig(api_base_url="http://127.0.0.1:18999", api_key="synthetic-test-key"))
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(backend))
    try:
        with pytest.raises(ValueError):
            client.admin_login("synthetic@example.test", "synthetic-password")
        assert requests == ["/auth/login", "/auth/logout"]
        assert not client._client.cookies
    finally:
        client.close()
