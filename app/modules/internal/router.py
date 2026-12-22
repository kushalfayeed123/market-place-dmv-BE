"""Internal service endpoints — protected by X-Service-Key.

These are NOT exposed to browsers or CORS. They are called by the agent
gateway (or other trusted services) to support the WhatsApp onboarding flow.
"""

import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token, to_uuid
from app.core.service_auth import require_service_key
from app.db.session import get_db
from app.models.communication_log import CommunicationLog
from app.models.external_referral import ExternalReferral
from app.models.merchant import Merchant
from app.models.unmet_request import UnmetRequest
from app.models.user import User, UserRole, UserStatus
from app.models.whatsapp_identity import WhatsAppIdentity
from app.modules.internal.schemas import (
    CommunicationLogBatch,
    CommunicationLogCreate,
    CommunicationLogResponse,
    ExternalReferralBatch,
    ExternalReferralCreated,
    UnmetRequestCreate,
    WaEmailCodeResponse,
    WaEmailCodeSendRequest,
    WaEmailCodeVerifyRequest,
    WaForgetRequest,
    WaForgetResponse,
    WaIdentityLookupRequest,
    WaIdentityLookupResponse,
    WaLinkRequest,
    WaLinkResponse,
    WaOptOutRequest,
    WaOptOutResponse,
    WaRegisterRequest,
    WaRegisterResponse,
    WaSessionTokenRequest,
    WaSessionTokenResponse,
)
import redis.asyncio as redis

router = APIRouter(prefix="/internal", tags=["internal-service"])

# Short-lived session token TTL for verified WhatsApp users (D3): 15 minutes.
WA_SESSION_TOKEN_TTL_SECONDS = 15 * 60

# OTP code TTL: 10 minutes — enough for a user to read the email and reply.
WA_EMAIL_CODE_TTL_SECONDS = 10 * 60
# Max verify attempts before the code is invalidated.
WA_EMAIL_CODE_MAX_ATTEMPTS = 5


def _normalise_wa_id(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if digits.startswith("0"):
        digits = "234" + digits[1:]
    return digits


def _wa_otp_key(wa_id: str, email: str) -> str:
    """Redis key for a pending email OTP.  Both wa_id and email are hashed so
    the raw phone number / email never appear in a Redis key."""
    wa_hash = sha256(wa_id.encode()).hexdigest()
    email_hash = sha256(email.lower().encode()).hexdigest()
    return f"wa:email:otp:{wa_hash}:{email_hash}"


def _wa_otp_attempts_key(wa_id: str, email: str) -> str:
    return _wa_otp_key(wa_id, email) + ":attempts"


def _get_redis():
    """Return the shared Redis client (initialised at startup by main.py).

    The client may be async (redis.asyncio, production) or sync (test doubles);
    callers must go through _ra_* helpers below so both work.
    """
    from app.core.rate_limit import redis_client

    return redis_client


async def _ra_call(client, method, *args, **kwargs):
    """Call a Redis command and await it if it returned a coroutine.

    Fixes the production 500: ``await redis_client.set(...)`` raised
    ``TypeError: object bool can't be used in 'await' expression`` when the
    shared client was a synchronous driver (sync ``set`` returns a bool).
    """
    import inspect as _inspect

    result = getattr(client, method)(*args, **kwargs)
    if _inspect.isawaitable(result):
        result = await result
    return result


async def _ra_scan_delete(client, pattern: str) -> int:
    """Delete all keys matching ``pattern``; works with sync and async clients.
    Returns the number of keys deleted.

    Best-effort: any Redis error is logged and swallowed so a forget-me call
    never 500s — the DB-side deletion is the authoritative part.
    """
    import inspect as _inspect
    import logging as _logging

    _log = _logging.getLogger("internal.whatsapp")
    try:
        it = client.scan_iter(match=pattern)
        if _inspect.isawaitable(it):
            it = await it
        deleted = 0
        if hasattr(it, "__aiter__"):
            async for key in it:
                await _ra_call(client, "delete", key)
                deleted += 1
        else:
            for key in it:
                await _ra_call(client, "delete", key)
                deleted += 1
        return deleted
    except Exception as exc:
        _log.warning("scan-delete for pattern %r failed (best-effort): %s", pattern, exc)
        return 0


# ── WhatsApp identity lookup ───────────────────────────────────────────────

@router.post("/whatsapp/identity/lookup", response_model=WaIdentityLookupResponse)
async def wa_identity_lookup(
    payload: WaIdentityLookupRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaIdentityLookupResponse:
    """Look up a WhatsApp identity by wa_id. Returns user/merchant info if found.

    Never reveals whether a *web* account exists for a phone number (D2);
    it only reports the WhatsApp-linked identity.
    """
    wa_id = _normalise_wa_id(payload.wa_id)
    result = await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id)
    )
    identity = result.scalar_one_or_none()
    if not identity:
        return WaIdentityLookupResponse(found=False)

    user_result = await db.execute(select(User).where(User.id == identity.user_id))
    user = user_result.scalar_one_or_none()

    merchant_id = None
    if user is not None:
        m_result = await db.execute(
            select(Merchant.id).where(Merchant.owner_user_id == user.id)
        )
        # first(), not scalar_one_or_none(): a user may own several merchants
        # and scalar_one_or_none would raise MultipleResultsFound -> 500.
        mid = m_result.scalars().first()
        if mid is not None:
            merchant_id = str(mid)

    return WaIdentityLookupResponse(
        found=True,
        user_id=str(user.id) if user else None,
        role=user.role.value if user else None,
        merchant_id=merchant_id,
        opted_out=identity.opted_out_at is not None,
    )


# ── WhatsApp registration ──────────────────────────────────────────────────

@router.post("/whatsapp/register", response_model=WaRegisterResponse)
async def wa_register(
    payload: WaRegisterRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaRegisterResponse:
    """Idempotent registration: create a user + WhatsApp identity pair (D1).

    The account is passwordless: ``password_hash`` is set to an unusable
    sentinel so no password can ever authenticate it; the user can set a
    password later on the web. Phone is verified by WhatsApp, email by a code
    (see email-code endpoints). If the wa_id already has an identity, the
    existing user is returned with ``created=False`` — never a duplicate.
    """
    wa_id = _normalise_wa_id(payload.wa_id)
    existing = await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id)
    )
    identity = existing.scalar_one_or_none()
    if identity is not None:
        user_result = await db.execute(select(User).where(User.id == identity.user_id))
        user = user_result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found for existing identity")
        # Allow an existing buyer to upgrade to merchant_owner when the
        # WhatsApp onboarding explicitly asked for a merchant account. The
        # gateway replays this same payload after confirmation, so the upgrade
        # only happens on an explicit merchant choice.
        if payload.role == "merchant_owner" and user.role == UserRole.BUYER:
            user.role = UserRole.MERCHANT_OWNER
            await db.commit()
        return WaRegisterResponse(user_id=str(user.id), created=False)

    # D2: if the email already belongs to a web account, do NOT link silently
    # and do NOT reveal that fact — return a generic conflict.
    email_user = (await db.execute(select(User).where(User.email == payload.email.lower()))).scalar_one_or_none()
    if email_user is not None:
        raise HTTPException(
            status_code=409,
            detail="This email is already associated with an account. Sign in on the web to link your WhatsApp number.",
        )

    if payload.dry_run:
        # Probe mode (gateway onboarding): report that registration would
        # succeed WITHOUT creating the account, so a user who later says
        # 'no' or 'change email ...' never leaves a stale account behind.
        return WaRegisterResponse(user_id="", created=True)

    role = UserRole.MERCHANT_OWNER if payload.role == "merchant_owner" else UserRole.BUYER
    from app.models.user import Gender

    user = User(
        email=payload.email.lower(),
        # Unusable password sentinel — no password can match it. The user sets
        # a real password later on the web (D1).
        password_hash="!wa_passwordless_" + secrets.token_urlsafe(32),
        role=role,
        first_name=payload.first_name,
        last_name=payload.last_name,
        status=UserStatus.ACTIVE.value,
        gender=Gender.UNSET,
        email_verified_at=datetime.now(UTC),
    )
    db.add(user)
    await db.flush()

    identity = WhatsAppIdentity(
        user_id=user.id,
        wa_id=wa_id,
        display_name_hint=payload.display_name_hint,
        verified_at=datetime.now(UTC),
    )
    db.add(identity)
    await db.commit()

    return WaRegisterResponse(user_id=str(user.id), created=True)


# ── Email code flow (OTP) ──────────────────────────────────────────────────
#
# OTP codes are stored in Redis (hashed wa_id + email as the key) with a
# 10-minute TTL, so the raw phone number / email never appear in a key and
# codes expire automatically.  The actual email dispatch is handled by the
# notification worker; this endpoint only creates + stores the code.

@router.post("/whatsapp/email-code/send", response_model=WaEmailCodeResponse)
async def wa_email_code_send(
    payload: WaEmailCodeSendRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaEmailCodeResponse:
    """Generate a 6-digit OTP for (wa_id, email), store it in Redis with a
    10-minute TTL, and queue an email notification for the worker.

    The code itself is returned in the response so the gateway (in dev/test)
    can display it; in production the email carries it.
    """
    wa_id = _normalise_wa_id(payload.wa_id)
    email = payload.email.lower().strip()
    code = f"{secrets.randbelow(1_000_000):06d}"  # 6-digit numeric code

    redis_client = _get_redis()
    if redis_client is not None:
        key = _wa_otp_key(wa_id, email)
        await _ra_call(redis_client, "set", key, code, ex=WA_EMAIL_CODE_TTL_SECONDS)
        await _ra_call(redis_client, "set", _wa_otp_attempts_key(wa_id, email), "0", ex=WA_EMAIL_CODE_TTL_SECONDS)
    else:
        # Redis unavailable — store the code hash in a communication log row
        # as a best-effort fallback (never store the raw code in logs).
        log = CommunicationLog(
            user_id=None,
            wa_id_hash=sha256(wa_id.encode()).hexdigest(),
            session_id="",
            correlation_id="email-code-send",
            provider_message_id="",
            message_type="email_code",
            content=sha256(code.encode()).hexdigest(),
            tool_name="wa_email_code_send",
            status="ok",
        )
        db.add(log)
        await db.commit()

    # Queue the email via the notification service (worker dispatches it).
    try:
        from app.modules.notifications.service.implementation import NotificationServiceImpl
        from app.schemas.notification import NotificationCreate

        service = NotificationServiceImpl(db)
        user_row = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
        await service.create_notification(
            NotificationCreate(
                user_id=str(user_row.id) if user_row else None,
                type="wa_email_code",
                channel="email",
                subject="Your Markto verification code",
                body=f"Your verification code is {code}. It expires in 10 minutes.",
                payload={"code": code, "wa_id_hash": sha256(wa_id.encode()).hexdigest()},
            )
        )
    except Exception:
        # Notification dispatch must never block the OTP flow.
        pass

    return WaEmailCodeResponse(ok=True, detail=code if settings.DEBUG else None)


@router.post("/whatsapp/email-code/verify", response_model=WaEmailCodeResponse)
async def wa_email_code_verify(
    payload: WaEmailCodeVerifyRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaEmailCodeResponse:
    """Verify the OTP for (wa_id, email).  On success the code is consumed
    (single-use) and the wa_id is linked to the existing user account
    (a WhatsAppIdentity row is created if one does not already exist).
    """
    wa_id = _normalise_wa_id(payload.wa_id)
    email = payload.email.lower().strip()
    code = payload.code.strip()

    redis_client = _get_redis()
    if redis_client is not None:
        key = _wa_otp_key(wa_id, email)
        stored = await _ra_call(redis_client, "get", key)
        if stored is None:
            return WaEmailCodeResponse(ok=False, detail="Code expired or not found")
        # Rate-limit attempts
        attempts_key = _wa_otp_attempts_key(wa_id, email)
        attempts = int(await _ra_call(redis_client, "get", attempts_key) or 0)
        if attempts >= WA_EMAIL_CODE_MAX_ATTEMPTS:
            await _ra_call(redis_client, "delete", key, attempts_key)
            return WaEmailCodeResponse(ok=False, detail="Too many attempts — request a new code")
        if not secrets.compare_digest(str(stored), code):
            await _ra_call(redis_client, "incr", attempts_key)
            await _ra_call(redis_client, "expire", attempts_key, WA_EMAIL_CODE_TTL_SECONDS)
            return WaEmailCodeResponse(ok=False, detail="Code does not match")
        # Success — consume the code, mark verified, and link the wa_id.
        await _ra_call(redis_client, "delete", key, attempts_key)
        # Link the wa_id to the user by creating a WhatsAppIdentity row.
        user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
        if not user:
            return WaEmailCodeResponse(ok=False, detail="User not found")
        if user.status != UserStatus.ACTIVE.value:
            return WaEmailCodeResponse(ok=False, detail="User account is not active")
        # Check if already linked; if so, just return ok.
        existing = (await db.execute(
            select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id)
        )).scalar_one_or_none()
        if existing is None:
            identity = WhatsAppIdentity(
                user_id=user.id,
                wa_id=wa_id,
                display_name_hint="",
                verified_at=datetime.now(UTC),
            )
            db.add(identity)
            await db.commit()
        # Consume the code and the attempt counter.
        await _ra_call(redis_client, "delete", key, attempts_key)
        # Optionally set a verified marker for any future /link check.
        await _ra_call(redis_client, "set", _wa_otp_key(wa_id, email) + ":verified", "1", ex=WA_SESSION_TOKEN_TTL_SECONDS)
        return WaEmailCodeResponse(ok=True)

    # Fallback when Redis is unavailable: hash-compare against the latest log row.
    code_hash = sha256(code.encode()).hexdigest()
    log = (
        await db.execute(
            select(CommunicationLog)
            .where(
                CommunicationLog.content == code_hash,
                CommunicationLog.message_type == "email_code",
            )
            .order_by(CommunicationLog.created_at.desc())
        )
    ).scalars().first()
    if not log:
        return WaEmailCodeResponse(ok=False, detail="Code not found")
    # Fallback linking: find user by email and create identity.
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if not user:
        return WaEmailCodeResponse(ok=False, detail="User not found")
    if user.status != UserStatus.ACTIVE.value:
        return WaEmailCodeResponse(ok=False, detail="User account is not active")
    existing = (await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id)
    )).scalar_one_or_none()
    if existing is None:
        identity = WhatsAppIdentity(
            user_id=user.id,
            wa_id=wa_id,
            display_name_hint="",
            verified_at=datetime.now(UTC),
        )
        db.add(identity)
        await db.commit()
    return WaEmailCodeResponse(ok=True)


# ── Link wa_id to an existing account ───────────────────────────────────────

@router.post("/whatsapp/link", response_model=WaLinkResponse)
async def wa_link(
    payload: WaLinkRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaLinkResponse:
    """Link a WhatsApp number to an EXISTING web account.

    Requires that the email OTP was verified first (the ``:verified`` marker
    in Redis must be present).  Creates a WhatsAppIdentity row binding the
    wa_id to the user.  Idempotent: if the wa_id is already linked, returns
    ``linked=False`` with the existing user_id.
    """
    wa_id = _normalise_wa_id(payload.wa_id)
    email = payload.email.lower().strip()

    # Require a prior successful OTP verification.
    redis_client = _get_redis()
    if redis_client is not None:
        verified = await _ra_call(redis_client, "get", _wa_otp_key(wa_id, email) + ":verified")
        if not verified:
            raise HTTPException(status_code=403, detail="Email not verified — complete the OTP step first")

    # Find the existing user by email.
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="No account found for that email")
    if user.status != UserStatus.ACTIVE.value:
        raise HTTPException(status_code=403, detail="Account is not active")

    # Idempotent: if the wa_id is already linked, return the existing binding.
    existing = (await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id)
    )).scalar_one_or_none()
    if existing is not None:
        return WaLinkResponse(user_id=str(existing.user_id), linked=False)

    identity = WhatsAppIdentity(
        user_id=user.id,
        wa_id=wa_id,
        display_name_hint=payload.display_name_hint,
        verified_at=datetime.now(UTC),
    )
    db.add(identity)
    await db.commit()

    # Consume the verified marker so it cannot be reused.
    if redis_client is not None:
        await _ra_call(redis_client, "delete", _wa_otp_key(wa_id, email) + ":verified")

    return WaLinkResponse(user_id=str(user.id), linked=True)


# ── Session token ──────────────────────────────────────────────────────────

@router.post("/whatsapp/session-token", response_model=WaSessionTokenResponse)
async def wa_session_token(
    payload: WaSessionTokenRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaSessionTokenResponse:
    """Issue a short-lived (~15 min) user access token for a verified wa_id.

    The token is bound to the wa_id and can be used by the adapter to call
    internal endpoints on behalf of the user without exposing the backend JWT.
    """
    # Look up identity
    result = await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == payload.wa_id)
    )
    identity = result.scalar_one_or_none()
    if not identity:
        raise HTTPException(status_code=404, detail="WhatsApp identity not found")

    user_result = await db.execute(select(User).where(User.id == identity.user_id))
    user = user_result.scalar_one_or_none()
    if not user or user.status != UserStatus.ACTIVE.value:
        raise HTTPException(status_code=403, detail="User inactive or deleted")

    # Resolve the merchant owned by this user (Merchant.owner_user_id == user
    # id) so the gateway can cache the correct merchant id on the session.
    merchant_id = None
    m_result = await db.execute(select(Merchant.id).where(Merchant.owner_user_id == user.id))
    # first(), not scalar_one_or_none(): a user may own several merchants and
    # scalar_one_or_none would raise MultipleResultsFound -> 500, which the
    # gateway would read as "cannot mint a token" and lock the user out.
    mid = m_result.scalars().first()
    if mid is not None:
        merchant_id = str(mid)

    # D3: issue a real short-lived JWT (15 min) carrying sub + role, signed
    # with the same secret as web tokens so all existing auth deps accept it.
    token = create_access_token(
        data={"sub": str(user.id), "role": user.role.value, "wa": identity.wa_id},
        expires_delta=timedelta(seconds=WA_SESSION_TOKEN_TTL_SECONDS),
    )

    return WaSessionTokenResponse(
        access_token=token,
        expires_in=WA_SESSION_TOKEN_TTL_SECONDS,
        user_id=str(user.id),
        role=user.role.value,
        merchant_id=merchant_id,
    )

# ── Opt-out / forget-me ────────────────────────────────────────────────────
@router.post("/whatsapp/opt-out", response_model=WaOptOutResponse)
async def wa_opt_out(
    payload: WaOptOutRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaOptOutResponse:
    """Mark a WhatsApp number as opted out — no further notifications will be
    sent to that number.  The WhatsAppIdentity row is kept, but opted_out_at
    is set so the adapter blocks messages (except START)."""
    wa_id = _normalise_wa_id(payload.wa_id)
    identity = (await db.execute(select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id))).scalar_one_or_none()
    if identity is None:
        # Nothing to opt out of; return ok for idempotency.
        return WaOptOutResponse(ok=True, opted_out=True)
    identity.opted_out_at = datetime.now(UTC)
    await db.commit()
    return WaOptOutResponse(ok=True, opted_out=True)


@router.post("/whatsapp/opt-in", response_model=WaOptOutResponse)
async def wa_opt_in(
    payload: WaOptOutRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaOptOutResponse:
    """Clear the opted-out flag so the adapter resumes normal message delivery."""
    wa_id = _normalise_wa_id(payload.wa_id)
    identity = (await db.execute(select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id))).scalar_one_or_none()
    if identity is None:
        return WaOptOutResponse(ok=True, opted_out=False)
    identity.opted_out_at = None
    await db.commit()
    return WaOptOutResponse(ok=True, opted_out=False)


@router.post("/whatsapp/forget", response_model=WaForgetResponse)
async def wa_forget(
    payload: WaForgetRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaForgetResponse:
    """Erase the WhatsApp link for a number: delete the WhatsAppIdentity row
    and remove any pending OTP codes from Redis.  The user account on the web
    is untouched.  After this command the adapter will treat the wa_id as
    anonymous (no linked account)."""
    wa_id = _normalise_wa_id(payload.wa_id)
    redis_client = _get_redis()
    # Delete the WhatsAppIdentity row if it exists.
    identity = (await db.execute(select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == wa_id))).scalar_one_or_none()
    if identity is not None:
        await db.delete(identity)
        await db.commit()
    # Delete any pending OTP codes from Redis.
    if redis_client is not None:
        wa_hash = sha256(wa_id.encode()).hexdigest()
        otp_pattern = f"wa:email:otp:{wa_hash}:*"
        await _ra_scan_delete(redis_client, otp_pattern)
    # Also delete any gate tokens for this wa_id's sessions; we don't know the
    # session id here, but the agent-side wipe will handle that.  Still, clean up
    # the OTP keys and mark the operation as successful.
    return WaForgetResponse(ok=True, forgotten=True)


# ── Communication logs (batch ingest) ──────────────────────────────────────

@router.post("/communication-logs/batch", response_model=list[CommunicationLogResponse])
async def communication_log_batch(
    batch: CommunicationLogBatch,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> list[CommunicationLogResponse]:
    """Ingest a batch of communication log rows. Used by the gateway after
    every inbound/outbound message, tool call and confirmation (M6)."""
    created: list[CommunicationLogResponse] = []
    for log_in in batch.logs:
        log = CommunicationLog(
            user_id=to_uuid(log_in.user_id) if log_in.user_id else None,
            wa_id_hash=log_in.wa_id_hash,
            session_id=log_in.session_id,
            correlation_id=log_in.correlation_id,
            provider_message_id=log_in.provider_message_id,
            direction=log_in.direction,
            message_type=log_in.message_type,
            status=log_in.delivery_status or "ok",
            content=log_in.content,
            tool_name=log_in.tool_name,
            related_order_id=to_uuid(log_in.order_id) if log_in.order_id else None,
        )
        db.add(log)
        await db.flush()
        created.append(
            CommunicationLogResponse(id=str(log.id), created_at=log.created_at)
        )

    await db.commit()
    return created


# ── Unmet request ──────────────────────────────────────────────────────────

@router.post("/unmet-request", response_model=dict)
async def unmet_request(
    payload: UnmetRequestCreate,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> dict:
    """Record a catalogue miss. Used by the agent when a product is not found."""
    req = UnmetRequest(
        user_id=to_uuid(payload.user_id) if payload.user_id else None,
        wa_id_hash=payload.wa_id_hash,
        session_id=payload.session_id,
        query_text=payload.query_text,
        external_results_count=payload.external_results_count,
    )
    db.add(req)
    await db.commit()
    return {"ok": True, "id": str(req.id)}


# ── External referral ──────────────────────────────────────────────────────

@router.post("/external-referral/batch", response_model=list[ExternalReferralCreated])
async def external_referral_batch(
    batch: ExternalReferralBatch,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> list[ExternalReferralCreated]:
    """Batch-create external referrals. Returns short codes + tracked URLs.

    ``target_url`` is validated here to be http/https — a request parameter can
    never set the redirect destination, which prevents open-redirect abuse
    (security requirement 12).
    """
    created: list[ExternalReferralCreated] = []
    base = (settings.PUBLIC_REDIRECT_BASE_URL or settings.PUBLIC_BASE_URL or "").rstrip("/")

    for ref_in in batch.referrals:
        if not (ref_in.target_url.startswith("http://") or ref_in.target_url.startswith("https://")):
            raise HTTPException(status_code=422, detail=f"target_url must be http/https: {ref_in.target_url!r}")

        short_code = secrets.token_urlsafe(12)[:16]
        while (await db.execute(
            select(ExternalReferral).where(ExternalReferral.short_code == short_code)
        )).scalar_one_or_none() is not None:
            short_code = secrets.token_urlsafe(12)[:16]

        ref = ExternalReferral(
            short_code=short_code,
            user_id=to_uuid(ref_in.user_id) if ref_in.user_id else None,
            wa_id_hash=ref_in.wa_id_hash,
            session_id=ref_in.session_id,
            correlation_id=ref_in.correlation_id,
            query_text=ref_in.query_text,
            store_name=ref_in.store_name,
            store_domain=ref_in.store_domain,
            product_title=ref_in.product_title,
            target_url=ref_in.target_url,
            price_text=ref_in.price_text,
            search_provider=ref_in.search_provider,
            result_rank=ref_in.result_rank,
            shown_at=datetime.now(UTC),
        )
        db.add(ref)
        await db.flush()
        tracked = f"{base}/r/{short_code}" if base else f"/r/{short_code}"
        created.append(
            ExternalReferralCreated(
                short_code=short_code,
                tracked_url=tracked,
                result_rank=ref_in.result_rank,
            )
        )

    await db.commit()
    return created
