# backend/app/tests/test_paystack_webhook_signature.py
"""
Tests for Paystack webhook signature verification (M0 prerequisite hardening).

When a real secret key is configured, POST /payments/webhooks/paystack must
verify X-Paystack-Signature = hex HMAC-SHA512(raw body, secret) with a
constant-time comparison and reject missing/invalid signatures with 401
BEFORE any state is read or written. In unconfigured stub mode (placeholder
key) unsigned payloads are still accepted so the dev stub flow keeps working.
"""

import hashlib
import hmac
import json

import pytest
from app.core.config import settings
from httpx import AsyncClient

WEBHOOK_URL = "/api/v1/payments/webhooks/paystack"
REAL_KEY = "sk_test_signature_verification_key"


def _payload() -> dict:
    return {"event": "charge.success", "data": {"id": "evt_sig_1", "reference": "paystack_ord_x_abc"}}


def _sign(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()


@pytest.fixture
def real_key(monkeypatch):
    """Configure a real-looking Paystack secret key (enables signature checks)."""
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", REAL_KEY)
    return REAL_KEY


@pytest.mark.asyncio
async def test_valid_signature_accepted(client: AsyncClient, real_key: str):
    body = json.dumps(_payload()).encode()
    resp = await client.post(
        WEBHOOK_URL,
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Paystack-Signature": _sign(body, real_key),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"


@pytest.mark.asyncio
async def test_invalid_signature_rejected_401(client: AsyncClient, real_key: str):
    body = json.dumps(_payload()).encode()
    resp = await client.post(
        WEBHOOK_URL,
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Paystack-Signature": "0" * 128,
        },
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_missing_signature_rejected_401(client: AsyncClient, real_key: str):
    resp = await client.post(WEBHOOK_URL, json=_payload())
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_signature_over_tampered_body_rejected(client: AsyncClient, real_key: str):
    """Sign one payload, send another: the signature must not match."""
    signed_body = json.dumps(_payload()).encode()
    tampered = json.dumps({"event": "charge.success", "data": {"id": "evt_sig_2", "reference": "paystack_ord_x_zzz"}}).encode()
    resp = await client.post(
        WEBHOOK_URL,
        content=tampered,
        headers={
            "Content-Type": "application/json",
            "X-Paystack-Signature": _sign(signed_body, real_key),
        },
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_stub_mode_accepts_unsigned_webhook(client: AsyncClient, monkeypatch):
    """With a placeholder key (stub mode), unsigned webhooks still work (dev flow)."""
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_your_test_key_here")
    resp = await client.post(WEBHOOK_URL, json=_payload())
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_rejected_webhook_writes_no_event(client: AsyncClient, db, real_key: str):
    """A forged webhook must not even create a WebhookEvent row."""
    from sqlalchemy import func, select

    from app.models.webhook_event import WebhookEvent

    body = json.dumps(_payload()).encode()
    resp = await client.post(
        WEBHOOK_URL,
        content=body,
        headers={"Content-Type": "application/json", "X-Paystack-Signature": "bad"},
    )
    assert resp.status_code == 401
    count = (await db.execute(select(func.count()).select_from(WebhookEvent))).scalar_one()
    assert count == 0
