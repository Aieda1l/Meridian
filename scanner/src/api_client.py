"""HTTP client for communicating with the Meridian backend API."""

from __future__ import annotations

import base64
import json
from uuid import UUID

import httpx

from .config import ScannerConfig
from .exceptions import ApiError

def _raise_for_status(resp: httpx.Response) -> None:
    """Raise ApiError with status code instead of generic httpx error."""
    if not resp.is_success:
        detail = resp.text[:200] if resp.text else f"HTTP {resp.status_code}"
        raise ApiError(resp.status_code, detail)


def _scan_response(resp: httpx.Response, *, checkout: bool) -> dict:
    _raise_for_status(resp)
    data = resp.json()
    if not isinstance(data, dict) or data.get("success") is not True or not isinstance(data.get("member_name"), str):
        raise ValueError("Invalid attendance response")
    if checkout:
        duration = data.get("duration_minutes")
        if type(duration) is not int or duration < 0:
            raise ValueError("Invalid checkout response")
    elif not isinstance(data.get("session_id"), str) or not isinstance(data.get("check_in_at"), str):
        raise ValueError("Invalid check-in response")
    return data


class ApiClient:
    def __init__(self, config: ScannerConfig):
        self.config = config
        self.base_url = config.api_base_url.rstrip("/")
        self.headers = {"X-Scanner-Key": config.api_key}
        self._client = httpx.Client(timeout=10.0)

    # ---------------------------------------------------------------
    # Scanner endpoints
    # ---------------------------------------------------------------

    def checkin(
        self,
        serial: str,
        nfc_payload: str | None,
        totp_code: str | None,
        method: str,
        selfie_b64: str | None = None,
    ) -> dict:
        resp = self._client.post(
            f"{self.base_url}/scanner/checkin",
            headers=self.headers,
            json={
                "serial": serial,
                "nfc_payload": nfc_payload,
                "totp_code": totp_code,
                "method": method,
                "selfie_base64": selfie_b64,
            },
        )
        return _scan_response(resp, checkout=False)

    def checkout(
        self,
        serial: str,
        nfc_payload: str | None,
        totp_code: str | None,
        method: str,
        selfie_b64: str | None = None,
    ) -> dict:
        resp = self._client.post(
            f"{self.base_url}/scanner/checkout",
            headers=self.headers,
            json={
                "serial": serial,
                "nfc_payload": nfc_payload,
                "totp_code": totp_code,
                "method": method,
                "selfie_base64": selfie_b64,
            },
        )
        return _scan_response(resp, checkout=True)

    def heartbeat(self, scanner_id: str, cache_version: int, queue_count: int = 0) -> dict:
        resp = self._client.post(
            f"{self.base_url}/scanner/heartbeat",
            headers=self.headers,
            json={
                "scanner_id": scanner_id,
                "cache_version": cache_version,
                "offline_queue_count": queue_count,
            },
        )
        _raise_for_status(resp)
        return resp.json()

    def fetch_cache(self) -> dict:
        resp = self._client.get(f"{self.base_url}/scanner/cache", headers=self.headers)
        _raise_for_status(resp)
        return resp.json()

    def flush_queue(self, events: list[dict]) -> dict:
        resp = self._client.post(
            f"{self.base_url}/scanner/flush-queue/v2",
            headers=self.headers,
            json={"events": events},
        )
        _raise_for_status(resp)
        return resp.json()

    def admin_login(self, email: str, password: str) -> dict:
        """Authenticate and obtain the current identity from the member endpoint."""
        resp = self._client.post(
            f"{self.base_url}/auth/login?client=admin",
            headers={"X-Meridian-Auth-Version": "2"},
            json={"email": email, "password": password},
        )
        _raise_for_status(resp)
        # The unsigned payload provides only the lookup ID; the member endpoint
        # authenticates the signed bearer and checks current account permissions.
        token = ""
        try:
            data = resp.json()
            access_token = data.get("access_token", "")
            if not isinstance(access_token, str):
                raise ValueError("Invalid administrator access token")
            token = access_token
            payload_b64 = token.split(".")[1]
            payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
            member_id = str(UUID(payload["sub"]))
            response = self._client.get(
                f"{self.base_url}/members/{member_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            _raise_for_status(response)
            profile = response.json()
            if profile.get("id") != member_id or profile.get("is_active") is not True:
                raise ValueError("Invalid administrator identity")
            return {"id": member_id, "role": profile.get("role", "")}
        finally:
            # Settings only need one authenticated identity check. Revoke the
            # temporary session and remove its cookies before returning.
            try:
                headers = {"X-Meridian-Auth-Version": "2"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                _raise_for_status(self._client.post(
                    f"{self.base_url}/auth/logout?client=admin",
                    headers=headers,
                ))
            finally:
                self._client.cookies.clear()

    def test_connection(self) -> bool:
        try:
            resp = self._client.post(
                f"{self.base_url}/scanner/heartbeat",
                headers=self.headers,
                json={"scanner_id": self.config.scanner_id, "cache_version": 0, "offline_queue_count": 0},
            )
            return resp.status_code == 200
        except Exception:
            return False

    def close(self) -> None:
        self._client.close()
