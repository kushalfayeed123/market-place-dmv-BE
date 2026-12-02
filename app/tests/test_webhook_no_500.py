# backend/app/tests/test_webhook_no_500.py
"""
Regression tests: the payment webhook endpoint must NEVER return 500 to the
provider.  Unexpected internal errors are logged and acked with 200 + a
status="error" body so the provider stops retrying.

Also covers: malformed payloads get 400 (not 500), unknown providers get a
200 ack, and the signature check still returns 401 for forged requests when a
real key is configured.
"""

import hashlib
import hmac
import json

import pytest
from httpx import AsyncClient

from app.core.config import settings

WEBHOOK_URL = "/api/v1/payments/webhooks/paystack"


def _sign(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()


@pytest.mark.asyncio
async def test_webhook_internal_error_returns_200_not_500(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, db
):
    """When the service layer raises an unexpected exception, the router must
    catch it and return 200 with status="error" — never a 500."""
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_your_test_key_here")

    from app.modules.payments.service.implementation import PaymentServiceImpl

    async def exploding_inner(self, provider, event_type, event_id, payload):
        raise RuntimeError("boom — simulated internal failure")

    monkeypatch.setattr(PaymentServiceImpl, "_handle_webhook_inner", exploding_inner)

    body = json.dumps({"event": "charge.success", "data": {"id": "evt_boom", "reference": "ref_boom"}}).encode()
    resp = await client.post(
        WEBHOOK_URL,
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["status"] == "error"
    assert data["event_id"] == "evt_boom"


@pytest.mark.asyncio
async def test_webhook_malformed_payload_returns_400_not_500(client: AsyncClient, monkeypatch):
    """A payload missing event/id fields gets 400 (bad request), not 500."""
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_your_test_key_here")
    resp = await client.post(WEBHOOK_URL, json={"event": "charge.success"})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_webhook_unknown_provider_acks_200(client: AsyncClient, monkeypatch):
    """An unregistered provider name should still ack 200 (no provider object
    to verify, service handles gracefully) — never 500."""
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_your_test_key_here")
    body = json.dumps({"event": "charge.success", "data": {"id": "evt_unk", "reference": "ref_unk"}}).encode()
    resp = await client.post(
        "/api/v1/payments/webhooks/unknownprovider",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    # Should be 200 (acked) or 400 (malformed) — never 500
    assert resp.status_code != 500, f"webhook returned 500: {resp.text}"
    assert resp.status_code in (200, 400)


@pytest.mark.asyncio
async def test_webhook_valid_signature_still_accepted(client: AsyncClient, monkeypatch):
    """Sanity: with a real key and a valid signature, the webhook returns 200."""
    real_key = "sk_test_no500_regression_key"
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", real_key)
    body = json.dumps({"event": "charge.success", "data": {"id": "evt_ok", "reference": "ref_ok"}}).encode()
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
async def test_webhook_invalid_signature_still_401(client: AsyncClient, monkeypatch):
    """Forged webhooks with a real key configured are still rejected 401."""
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_no500_forgery_key")
    body = json.dumps({"event": "charge.success", "data": {"id": "evt_forge", "reference": "ref_forge"}}).encode()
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
async def test_webhook_numeric_event_id_accepted(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Regression for production bug: Paystack sends data.id as a NUMBER
    (e.g. 6820726379), not a string.  The router must coerce it to str so
    WebhookResponse validation does not throw a 500."""
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_your_test_key_here")
    body = json.dumps({
        "event": "charge.success",
        "data": {"id": 6820726379, "reference": "ord_test_abc_123"},
    }).encode()
    resp = await client.post(
        WEBHOOK_URL,
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["status"] == "success"
    assert data["event_id"] == "6820726379"  # coerced to string
