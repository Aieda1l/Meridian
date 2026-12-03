from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pyotp
import pytest

from app.services import scan_validation


@pytest.mark.asyncio
async def test_validate_nfc_payload_accepts_valid_hmac(monkeypatch) -> None:
    serial = "member-pass-123"
    member_secret = "member-secret"
    server_secret = "server-secret"

    monkeypatch.setattr(scan_validation, "pgp_decrypt", AsyncMock(return_value=member_secret))
    monkeypatch.setattr(scan_validation.settings, "NFC_HMAC_SECRET", server_secret)

    signature = hmac.new(
        server_secret.encode(),
        f"{serial}:{member_secret}".encode(),
        hashlib.sha256,
    ).hexdigest()
    payload = f"frcattend://checkin?serial={serial}&payload={signature}"

    assert await scan_validation.validate_nfc_payload(
        pass_serial=serial,
        nfc_payload=payload,
        member_totp_secret_encrypted=b"ciphertext",
        db=object(),
    )
    for invalid in (
        payload.replace("frcattend://", "https://"),
        payload.replace("serial=member-pass-123", "serial=other"),
        payload + "&serial=other",
        payload + "&payload=",
        payload.replace(signature, "é" * 64),
    ):
        assert not await scan_validation.validate_nfc_payload(
            pass_serial=serial, nfc_payload=invalid,
            member_totp_secret_encrypted=b"ciphertext", db=object(),
        )


@pytest.mark.asyncio
async def test_validate_nfc_payload_rejects_malformed_signature(monkeypatch) -> None:
    monkeypatch.setattr(scan_validation, "pgp_decrypt", AsyncMock(return_value="member-secret"))
    monkeypatch.setattr(scan_validation.settings, "NFC_HMAC_SECRET", "server-secret")

    assert not await scan_validation.validate_nfc_payload(
        pass_serial="member-pass-123",
        nfc_payload="frcattend://checkin?serial=member-pass-123&payload=too-short",
        member_totp_secret_encrypted=b"ciphertext",
        db=object(),
    )


def test_matching_totp_steps_accepts_clock_drift():
    at = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    totp = pyotp.TOTP("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    step = totp.timecode(at)
    for offset in (-1, 0, 1):
        code = totp.at(at + timedelta(seconds=30 * offset))
        assert scan_validation.matching_totp_steps(code, totp.secret, at) == [step + offset]


def test_matching_totp_steps_rejects_outside_window():
    at = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    totp = pyotp.TOTP("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    code = totp.at(at + timedelta(seconds=60))
    assert scan_validation.matching_totp_steps(code, totp.secret, at) == []


def test_matching_totp_steps_rejects_non_ascii_digits():
    at = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    totp = pyotp.TOTP("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    non_ascii_code = "".join(chr(ord(digit) + 0xFEE0) for digit in totp.at(at))
    assert scan_validation.matching_totp_steps(non_ascii_code, totp.secret, at) == []
