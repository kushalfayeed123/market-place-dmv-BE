# backend/app/tests/test_internal_whatsapp.py
"""M2: internal service endpoints — X-Service-Key guard, identity lookup,
idempotent registration, session token, redirects, admin summary."""

import hashlib
import hmac
import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.models.external_referral import ExternalReferral
from app.models.user import User
from app.models.whatsapp_identity import WhatsAppIdentity

SVC = "test-internal-service-key"
HEADERS = {"X-Service-Key": SVC}


@pytest.fixture(autouse=True)
def _service_key(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_SERVICE_KEY", SVC)
    monkeypatch.setattr(settings, "PUBLIC_REDIRECT_BASE_URL", "https://api.test")
    yield


# ── Guard ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_internal_rejects_missing_key(client: AsyncClient):
    resp = await client.post("/api/v1/internal/whatsapp/identity/lookup", json={"wa_id": "234"})
    assert resp.status_code in (401, 503)


@pytest.mark.asyncio
async def test_internal_rejects_wrong_key(client: AsyncClient):
    resp = await client.post(
        "/api/v1/internal/whatsapp/identity/lookup",
        json={"wa_id": "234"},
        headers={"X-Service-Key": "wrong"},
    )
    assert resp.status_code == 401


# ── Identity lookup ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_lookup_unknown_wa_id(client: AsyncClient, db):
    resp = await client.post(
        "/api/v1/internal/whatsapp/identity/lookup",
        json={"wa_id": "2348000000000"},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json()["found"] is False


@pytest.mark.asyncio
async def test_register_then_lookup(client: AsyncClient, db):
    reg = await client.post(
        "/api/v1/internal/whatsapp/register",
        json={
            "wa_id": "2348000000001",
            "email": "wa1@example.com",
            "first_name": "Wa",
            "last_name": "User",
            "role": "buyer",
        },
        headers=HEADERS,
    )
    assert reg.status_code == 200
    user_id = reg.json()["user_id"]
    assert reg.json()["created"] is True

    # Idempotent: second register returns created=False, same user
    reg2 = await client.post(
        "/api/v1/internal/whatsapp/register",
        json={
            "wa_id": "2348000000001",
            "email": "wa1@example.com",
            "first_name": "Wa",
            "role": "buyer",
        },
        headers=HEADERS,
    )
    assert reg2.json()["created"] is False
    assert reg2.json()["user_id"] == user_id

    # Lookup now finds it
    lk = await client.post(
        "/api/v1/internal/whatsapp/identity/lookup",
        json={"wa_id": "2348000000001"},
        headers=HEADERS,
    )
    assert lk.json()["found"] is True
    assert lk.json()["user_id"] == user_id
    assert lk.json()["role"] == "buyer"

    # wa_id stored normalised
    row = (await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == "2348000000001")
    )).scalar_one_or_none()
    assert row is not None
    # passwordless: hash is the unusable sentinel
    user = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
    assert user.password_hash.startswith("!wa_passwordless_")


@pytest.mark.asyncio
async def test_register_existing_email_conflict_no_enumeration(client: AsyncClient, db):
    """D2: if the email already belongs to a web account, registration must
    return a generic 409 and NOT reveal the account exists."""
    from app.models.user import UserRole, UserStatus

    from app.models.user import Gender

    existing = User(
        email="web@example.com",
        password_hash="hash",
        role=UserRole.BUYER,
        status=UserStatus.ACTIVE.value,
        gender=Gender.UNSET,
    )
    db.add(existing)
    await db.commit()

    resp = await client.post(
        "/api/v1/internal/whatsapp/register",
        json={
            "wa_id": "2348000000002",
            "email": "web@example.com",
            "first_name": "X",
            "role": "buyer",
        },
        headers=HEADERS,
    )
    assert resp.status_code == 409
    # No wa identity should have been created for the new number
    row = (await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == "2348000000002")
    )).scalar_one_or_none()
    assert row is None


# ── Email OTP + link flow ──────────────────────────────────────────────────

@pytest.fixture
def fake_redis(monkeypatch):
    """In-memory Redis stand-in for the OTP store (no real Redis in tests)."""
    import fakeredis.aioredis as fakeredis

    client = fakeredis.FakeRedis(decode_responses=True)
    import app.core.rate_limit as rl

    monkeypatch.setattr(rl, "redis_client", client)
    return client


@pytest.mark.asyncio
async def test_email_code_send_and_verify_links_wa_id(client: AsyncClient, db, fake_redis):
    """Full OTP→link flow: existing web user, send code, verify code, wa_id linked."""
    from app.models.user import Gender, UserRole, UserStatus

    existing = User(
        email="linkme@example.com",
        password_hash="hash",
        role=UserRole.BUYER,
        status=UserStatus.ACTIVE.value,
        gender=Gender.UNSET,
    )
    db.add(existing)
    await db.commit()

    wa = "2348000000010"
    # 1. Send code
    send = await client.post(
        "/api/v1/internal/whatsapp/email-code/send",
        json={"wa_id": wa, "email": "linkme@example.com"},
        headers=HEADERS,
    )
    assert send.status_code == 200
    assert send.json()["ok"] is True
    # Code is stored in Redis under the hashed key
    from hashlib import sha256 as _sha

    key = f"wa:email:otp:{_sha(wa.encode()).hexdigest()}:{_sha(b'linkme@example.com').hexdigest()}"
    code = await fake_redis.get(key)
    assert code is not None and len(code) == 6

    # 2. Wrong code rejected
    bad = await client.post(
        "/api/v1/internal/whatsapp/email-code/verify",
        json={"wa_id": wa, "email": "linkme@example.com", "code": "000000" if code != "000000" else "111111"},
        headers=HEADERS,
    )
    assert bad.json()["ok"] is False

    # 3. Correct code accepted and links the wa_id
    ok = await client.post(
        "/api/v1/internal/whatsapp/email-code/verify",
        json={"wa_id": wa, "email": "linkme@example.com", "code": code},
        headers=HEADERS,
    )
    assert ok.status_code == 200
    assert ok.json()["ok"] is True

    # WhatsAppIdentity row created linking wa_id → existing user
    row = (await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa)
    )).scalar_one_or_none()
    assert row is not None
    assert str(row.user_id) == str(existing.id)

    # Code is single-use: second verify with same code fails
    again = await client.post(
        "/api/v1/internal/whatsapp/email-code/verify",
        json={"wa_id": wa, "email": "linkme@example.com", "code": code},
        headers=HEADERS,
    )
    assert again.json()["ok"] is False


@pytest.mark.asyncio
async def test_email_code_verify_unknown_code(client: AsyncClient, db, fake_redis):
    resp = await client.post(
        "/api/v1/internal/whatsapp/email-code/verify",
        json={"wa_id": "2348000000011", "email": "nobody@example.com", "code": "123456"},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is False


@pytest.mark.asyncio
async def test_email_code_too_many_attempts(client: AsyncClient, db, fake_redis):
    """After WA_EMAIL_CODE_MAX_ATTEMPTS wrong tries the code is invalidated."""
    from app.models.user import Gender, UserRole, UserStatus

    u = User(
        email="spam@example.com", password_hash="h",
        role=UserRole.BUYER, status=UserStatus.ACTIVE.value, gender=Gender.UNSET,
    )
    db.add(u)
    await db.commit()
    wa = "2348000000012"
    await client.post(
        "/api/v1/internal/whatsapp/email-code/send",
        json={"wa_id": wa, "email": "spam@example.com"}, headers=HEADERS,
    )
    from hashlib import sha256 as _sha

    key = f"wa:email:otp:{_sha(wa.encode()).hexdigest()}:{_sha(b'spam@example.com').hexdigest()}"
    real_code = await fake_redis.get(key)
    wrong = "000000" if real_code != "000000" else "111111"
    for _ in range(5):
        r = await client.post(
            "/api/v1/internal/whatsapp/email-code/verify",
            json={"wa_id": wa, "email": "spam@example.com", "code": wrong},
            headers=HEADERS,
        )
        assert r.json()["ok"] is False
    # 6th attempt (even with the CORRECT code) must fail — code invalidated
    r = await client.post(
        "/api/v1/internal/whatsapp/email-code/verify",
        json={"wa_id": wa, "email": "spam@example.com", "code": real_code},
        headers=HEADERS,
    )
    assert r.json()["ok"] is False


@pytest.mark.asyncio
async def test_link_requires_verified_otp(client: AsyncClient, db, fake_redis):
    """POST /whatsapp/link must 403 if the OTP was not verified first."""
    from app.models.user import Gender, UserRole, UserStatus

    u = User(
        email="guard@example.com", password_hash="h",
        role=UserRole.BUYER, status=UserStatus.ACTIVE.value, gender=Gender.UNSET,
    )
    db.add(u)
    await db.commit()
    resp = await client.post(
        "/api/v1/internal/whatsapp/link",
        json={"wa_id": "2348000000013", "email": "guard@example.com"},
        headers=HEADERS,
    )
    assert resp.status_code == 403


# ── Opt-out / forget-me ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_opt_out_then_opt_in(client: AsyncClient, db):
    """Register a wa_id, opt out, verify lookup reports opted_out=True, then
    opt back in and confirm the flag is cleared."""
    await client.post(
        "/api/v1/internal/whatsapp/register",
        json={"wa_id": "2348000000020", "email": "oo@example.com", "first_name": "O", "role": "buyer"},
        headers=HEADERS,
    )
    # Opt out
    r = await client.post(
        "/api/v1/internal/whatsapp/opt-out",
        json={"wa_id": "2348000000020"}, headers=HEADERS,
    )
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["opted_out"] is True
    lk = await client.post(
        "/api/v1/internal/whatsapp/identity/lookup",
        json={"wa_id": "2348000000020"}, headers=HEADERS,
    )
    assert lk.json()["opted_out"] is True
    # Opt back in
    r2 = await client.post(
        "/api/v1/internal/whatsapp/opt-in",
        json={"wa_id": "2348000000020"}, headers=HEADERS,
    )
    assert r2.json()["opted_out"] is False
    lk2 = await client.post(
        "/api/v1/internal/whatsapp/identity/lookup",
        json={"wa_id": "2348000000020"}, headers=HEADERS,
    )
    assert lk2.json()["opted_out"] is False


class SyncFakeRedis:
    """Synchronous Redis double: every command returns a plain value (like the
    sync redis-py driver that caused the production TypeError on await)."""

    def __init__(self):
        self.store = {}

    def set(self, key, value, ex=None):
        self.store[key] = value
        return True  # sync driver returns bool, NOT a coroutine

    def get(self, key):
        return self.store.get(key)

    def delete(self, *keys):
        n = 0
        for k in keys:
            if k in self.store:
                del self.store[k]
                n += 1
        return n

    def incr(self, key):
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    def expire(self, key, seconds):
        return True

    def scan_iter(self, match=None):
        import fnmatch

        for k in list(self.store.keys()):
            if match is None or fnmatch.fnmatch(k, match):
                yield k  # sync iterator, NOT async


@pytest.mark.asyncio
async def test_otp_flow_works_with_sync_redis_driver(client: AsyncClient, db, monkeypatch):
    """Regression for the production 500: `await redis_client.set(...)` raised
    `TypeError: object bool can't be used in 'await' expression` when the
    shared client was a synchronous driver.  All OTP endpoints must work
    with either driver."""
    import app.core.rate_limit as rl
    from app.models.user import Gender, UserRole, UserStatus

    sync_redis = SyncFakeRedis()
    monkeypatch.setattr(rl, "redis_client", sync_redis)

    u = User(
        email="sync@example.com", password_hash="h",
        role=UserRole.BUYER, status=UserStatus.ACTIVE.value, gender=Gender.UNSET,
    )
    db.add(u)
    await db.commit()
    wa = "2348000000030"

    # send must not raise TypeError
    r = await client.post(
        "/api/v1/internal/whatsapp/email-code/send",
        json={"wa_id": wa, "email": "sync@example.com"}, headers=HEADERS,
    )
    assert r.status_code == 200 and r.json()["ok"] is True

    from hashlib import sha256 as _sha
    key = f"wa:email:otp:{_sha(wa.encode()).hexdigest()}:{_sha(b'sync@example.com').hexdigest()}"
    code = sync_redis.store[key]

    # wrong code
    r = await client.post(
        "/api/v1/internal/whatsapp/email-code/verify",
        json={"wa_id": wa, "email": "sync@example.com", "code": "999999" if code != "999999" else "000000"},
        headers=HEADERS,
    )
    assert r.json()["ok"] is False

    # correct code links
    r = await client.post(
        "/api/v1/internal/whatsapp/email-code/verify",
        json={"wa_id": wa, "email": "sync@example.com", "code": code},
        headers=HEADERS,
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    row = (await db.execute(select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa))).scalar_one_or_none()
    assert row is not None

    # forget must not raise on scan_iter/delete either
    r = await client.post(
        "/api/v1/internal/whatsapp/forget",
        json={"wa_id": wa}, headers=HEADERS,
    )
    assert r.status_code == 200 and r.json()["forgotten"] is True
    row = (await db.execute(select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa))).scalar_one_or_none()
    assert row is None


class _ExplodingScanClient(SyncFakeRedis):
    """Sync client whose scan_iter raises — forget-me must not 500."""

    def scan_iter(self, match=None):
        raise RuntimeError("redis scan blew up")
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_forget_survives_broken_scan(client: AsyncClient, db, monkeypatch):
    """If the Redis scan-delete fails, /whatsapp/forget must still delete the
    identity row and return 200 (best-effort OTP cleanup)."""
    import app.core.rate_limit as rl
    from app.models.user import Gender, UserRole, UserStatus

    monkeypatch.setattr(rl, "redis_client", _ExplodingScanClient())
    u = User(
        email="scanbreak@example.com", password_hash="h",
        role=UserRole.BUYER, status=UserStatus.ACTIVE.value, gender=Gender.UNSET,
    )
    db.add(u)
    await db.commit()
    wa = "2348000000031"
    await client.post(
        "/api/v1/internal/whatsapp/register",
        json={"wa_id": wa, "email": "scanbreak@example.com", "first_name": "S", "role": "buyer"},
        headers=HEADERS,
    )
    r = await client.post("/api/v1/internal/whatsapp/forget", json={"wa_id": wa}, headers=HEADERS)
    assert r.status_code == 200 and r.json()["forgotten"] is True
    row = (await db.execute(select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa))).scalar_one_or_none()
    assert row is None


@pytest.mark.asyncio
async def test_forget_deletes_identity_and_otp(client: AsyncClient, db, fake_redis):
    """POST /whatsapp/forget must delete the WhatsAppIdentity row and any
    pending OTP codes in Redis."""
    from hashlib import sha256 as _sha
    from app.models.user import Gender, UserRole, UserStatus

    u = User(
        email="forget@example.com", password_hash="h",
        role=UserRole.BUYER, status=UserStatus.ACTIVE.value, gender=Gender.UNSET,
    )
    db.add(u)
    await db.commit()
    wa = "2348000000021"
    await client.post(
        "/api/v1/internal/whatsapp/register",
        json={"wa_id": wa, "email": "forget@example.com", "first_name": "F", "role": "buyer"},
        headers=HEADERS,
    )
    # Plant an OTP key in Redis
    await client.post(
        "/api/v1/internal/whatsapp/email-code/send",
        json={"wa_id": wa, "email": "forget@example.com"}, headers=HEADERS,
    )
    wa_hash = _sha(wa.encode()).hexdigest()
    email_hash = _sha(b"forget@example.com").hexdigest()
    otp_key = f"wa:email:otp:{wa_hash}:{email_hash}"
    assert await fake_redis.get(otp_key) is not None

    # Forget
    r = await client.post(
        "/api/v1/internal/whatsapp/forget",
        json={"wa_id": wa}, headers=HEADERS,
    )
    assert r.status_code == 200 and r.json()["forgotten"] is True
    # Identity row gone
    row = (await db.execute(select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa))).scalar_one_or_none()
    assert row is None
    # OTP key gone
    assert await fake_redis.get(otp_key) is None
    # Lookup now reports not found
    lk = await client.post(
        "/api/v1/internal/whatsapp/identity/lookup",
        json={"wa_id": wa}, headers=HEADERS,
    )
    assert lk.json()["found"] is False


# ── Session token ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_session_token_for_verified_identity(client: AsyncClient, db):
    await client.post(
        "/api/v1/internal/whatsapp/register",
        json={"wa_id": "2348000000003", "email": "tok@example.com", "first_name": "T", "role": "buyer"},
        headers=HEADERS,
    )
    resp = await client.post(
        "/api/v1/internal/whatsapp/session-token",
        json={"wa_id": "2348000000003"},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["expires_in"] == 900  # 15 minutes (D3)
    assert body["access_token"]
    assert body["role"] == "buyer"


@pytest.mark.asyncio
async def test_session_token_includes_merchant_id_for_merchant_owner(client: AsyncClient, db):
    """The session-token response must carry the merchant id (Merchant row with
    owner_user_id == user id) so the gateway can cache it on the session."""
    from app.models.merchant import Merchant
    from app.models.user import Gender, UserRole, UserStatus

    from app.models.commission_plan import CommissionPlan

    u = User(
        email="merchant-tok@example.com", password_hash="h",
        role=UserRole.MERCHANT_OWNER, status=UserStatus.ACTIVE.value, gender=Gender.UNSET,
    )
    db.add(u)
    await db.flush()
    plan = CommissionPlan(name="tok-plan", percentage_bps=1000)
    db.add(plan)
    await db.flush()
    m = Merchant(
        owner_user_id=u.id, business_name="Tok Shop",
        slug="tok-shop", commission_plan_id=plan.id,
    )
    db.add(m)
    await db.commit()

    # Create the WhatsApp identity directly, bound to the merchant-owner user u
    # (register would 409 because the email already belongs to u).
    from app.models.whatsapp_identity import WhatsAppIdentity as WI
    from datetime import datetime, UTC

    wa = "2348000000040"
    db.add(WI(user_id=u.id, wa_id=wa, verified_at=datetime.now(UTC)))
    await db.commit()

    resp = await client.post(
        "/api/v1/internal/whatsapp/session-token",
        json={"wa_id": wa}, headers=HEADERS,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["merchant_id"] == str(m.id), f"expected merchant id {m.id}, got {body.get('merchant_id')}"
    assert body["merchant_id"] != body["user_id"], "merchant id must not equal user id"


@pytest.mark.asyncio
async def test_session_token_merchant_id_none_for_plain_buyer(client: AsyncClient, db):
    """A buyer with no merchant row gets merchant_id=None."""
    await client.post(
        "/api/v1/internal/whatsapp/register",
        json={"wa_id": "2348000000041", "email": "buyer-tok@example.com", "first_name": "B", "role": "buyer"},
        headers=HEADERS,
    )
    resp = await client.post(
        "/api/v1/internal/whatsapp/session-token",
        json={"wa_id": "2348000000041"}, headers=HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json()["merchant_id"] is None


@pytest.mark.asyncio
async def test_session_token_unknown_404(client: AsyncClient):
    resp = await client.post(
        "/api/v1/internal/whatsapp/session-token",
        json={"wa_id": "2349999999999"},
        headers=HEADERS,
    )
    assert resp.status_code == 404


# ── External referral batch + public redirect ─────────────────────────────

@pytest.mark.asyncio
async def test_referral_batch_and_redirect(client: AsyncClient, db):
    batch = {
        "referrals": [
            {
                "query_text": "iphone 15",
                "store_name": "Jumia",
                "store_domain": "jumia.com.ng",
                "product_title": "iPhone 15",
                "target_url": "https://jumia.com.ng/iphone-15",
                "search_provider": "serper",
                "result_rank": 1,
            }
        ]
    }
    resp = await client.post(
        "/api/v1/internal/external-referral/batch", json=batch, headers=HEADERS
    )
    assert resp.status_code == 200
    created = resp.json()
    assert len(created) == 1
    code = created[0]["short_code"]
    assert created[0]["tracked_url"].endswith(f"/r/{code}")

    # Public redirect: no auth, no service key
    r = await client.get(f"/r/{code}", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "https://jumia.com.ng/iphone-15"

    # Click counted
    row = (await db.execute(
        select(ExternalReferral).where(ExternalReferral.short_code == code)
    )).scalar_one_or_none()
    assert row.click_count == 1
    assert row.first_clicked_at is not None

    # Unknown code -> 404
    r2 = await client.get("/r/doesnotexist", follow_redirects=False)
    assert r2.status_code == 404


@pytest.mark.asyncio
async def test_referral_rejects_non_http_url(client: AsyncClient):
    batch = {
        "referrals": [
            {
                "query_text": "x",
                "store_name": "Evil",
                "store_domain": "evil.com",
                "target_url": "javascript:alert(1)",
                "search_provider": "serper",
                "result_rank": 1,
            }
        ]
    }
    resp = await client.post(
        "/api/v1/internal/external-referral/batch", json=batch, headers=HEADERS
    )
    assert resp.status_code == 422  # no open redirect


@pytest.mark.asyncio
async def test_redirect_cannot_be_influenced_by_query(client: AsyncClient, db):
    """Security req 12: the destination is ONLY the stored target_url."""
    batch = {
        "referrals": [
            {
                "query_text": "x",
                "store_name": "S",
                "store_domain": "s.com",
                "target_url": "https://s.com/original",
                "search_provider": "serper",
                "result_rank": 1,
            }
        ]
    }
    created = (await client.post(
        "/api/v1/internal/external-referral/batch", json=batch, headers=HEADERS
    )).json()
    code = created[0]["short_code"]
    r = await client.get(
        f"/r/{code}?to=https://evil.example", follow_redirects=False
    )
    assert r.status_code == 302
    assert r.headers["location"] == "https://s.com/original"


# ── Unmet request ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unmet_request_recorded(client: AsyncClient, db):
    from app.models.unmet_request import UnmetRequest

    resp = await client.post(
        "/api/v1/internal/unmet-request",
        json={"query_text": "flux capacitor", "external_results_count": 3},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    rows = (await db.execute(select(UnmetRequest))).scalars().all()
    assert len(rows) == 1
    assert rows[0].query_text == "flux capacitor"


# ── Admin summary (platform_admin only) ────────────────────────────────────

@pytest.mark.asyncio
async def test_admin_summary_requires_admin(client: AsyncClient, db):
    from app.core.security import create_access_token
    from app.models.user import Gender, UserRole, UserStatus

    buyer = User(
        email="buyer2@example.com", password_hash="h",
        role=UserRole.BUYER, status=UserStatus.ACTIVE.value, gender=Gender.UNSET,
    )
    db.add(buyer)
    await db.commit()
    token = create_access_token({"sub": str(buyer.id), "role": "buyer"})
    resp = await client.get(
        "/admin/external-referrals/summary",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403
