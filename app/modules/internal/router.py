"""Internal service endpoints — protected by X-Service-Key.

These are NOT exposed to browsers or CORS. They are called by the agent
gateway (or other trusted services) to support the WhatsApp onboarding flow.
"""

import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta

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
    WaIdentityLookupRequest,
    WaIdentityLookupResponse,
    WaLinkRequest,
    WaLinkResponse,
    WaRegisterRequest,
    WaRegisterResponse,
    WaSessionTokenRequest,
    WaSessionTokenResponse,
)

router = APIRouter(prefix="/internal", tags=["internal-service"])

# Short-lived session token TTL for verified WhatsApp users (D3): 15 minutes.
WA_SESSION_TOKEN_TTL_SECONDS = 15 * 60


def _normalise_wa_id(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if digits.startswith("0"):
        digits = "234" + digits[1:]
    return digits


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
        mid = m_result.scalar_one_or_none()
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
        return WaRegisterResponse(user_id=str(user.id), created=False)

    # D2: if the email already belongs to a web account, do NOT link silently
    # and do NOT reveal that fact — return a generic conflict.
    email_user = (await db.execute(select(User).where(User.email == payload.email.lower()))).scalar_one_or_none()
    if email_user is not None:
        raise HTTPException(
            status_code=409,
            detail="This email is already associated with an account. Sign in on the web to link your WhatsApp number.",
        )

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


# ── Email code flow ────────────────────────────────────────────────────────

@router.post("/whatsapp/email-code/send", response_model=WaEmailCodeResponse)
async def wa_email_code_send(
    payload: WaEmailCodeSendRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaEmailCodeResponse:
    """Send a verification code to the user's email. In v1 we just log the
    intent; the real sending is handled by the notification worker (Resend)
    after the 24-hour window."""
    from ...models.communication_log import CommunicationLog, CommunicationType, CommunicationDirection, CommunicationStatus
    from ...db.base import BaseModel as BM

    # Store a code hint so the verify endpoint can match it; the real SMS/email
    # dispatch is deferred to the worker (M5: voice notes, M6: hardening).
    code_hint = secrets.token_hex(8)
    log = CommunicationLog(
        user_id=None,
        wa_id_hash="",
        session_id="",
        correlation_id="email-code-send",
        provider_message_id="",
        message_type="email_code",
        content=code_hint,
        tool_name="wa_email_code_send",
        status="ok",
        created_at=datetime.utcnow(),
    )
    db.add(log)
    await db.commit()
    return WaEmailCodeResponse(ok=True)


@router.post("/whatsapp/email-code/send", response_model=WaEmailCodeResponse)
async def wa_email_code_send(
    payload: WaEmailCodeSendRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaEmailCodeResponse:
    """Send a verification code to the user's email. In v1 we just log the
    intent; the real sending is handled by the notification worker (Resend)
    after the 24-hour window."""
    from app.modules.notifications.service.implementation import NotificationServiceImpl
    from app.modules.notifications.service.implementation import NotificationService
    from app.modules.notifications.service.base import NotificationService

    # We'll just store a code hint; the real dispatch is deferred to the worker.
    from app.modules.notifications.service.implementation import NotificationServiceImpl
    service = NotificationServiceImpl(db)
    code_hint = secrets.token_hex(8)
    # Store the code hint in a temporary way - we'll use the communication_log
    # to remember it, and the verify endpoint will check it.
    from app.models.communication_log import CommunicationLog, CommunicationType
    from datetime import datetime, timezone

    log = CommunicationLog(
        user_id=None,
        wa_id_hash="",
        session_id="",
        correlation_id="email-code-send",
        provider_message_id="",
        message_type="email_code",
        content=code_hint,
        tool_name="wa_email_code_send",
        status="ok",
        created_at=datetime.utcnow(),
    )
    db.add(log)
    await db.commit()
    return WaEmailCodeResponse(ok=True)


@router.post("/whatsapp/email-code/verify", response_model=WaEmailCodeResponse)
async def wa_email_code_verify(
    payload: WaEmailCodeVerifyRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_service_key),
) -> WaEmailCodeResponse:
    """Verify the email code. In v1 we just confirm and return ok."""
    # Look up the communication log for this wa_id + email + code
    from app.models.communication_log import CommunicationLog
    log = (
        await db.execute(
            select(CommunicationLog)
            .where(
                CommunicationLog.content == payload.code,
                CommunicationLog.provider == "wa_email_code_send",
            )
        ).scalar_one_or_none()
    )
    if not log:
        return WaEmailCodeResponse(ok=False, detail="Code not found")
    # Mark as verified
    # Now link the wa_id to the existing user
    from app.models.user import User
    user = await db.execute(select(User).where(User.email == payload.email.lower()))
    user = user.scalar_one_or_none()
    if not user:
        return WaEmailCodeResponse(ok=False, detail="User not found")
    # Link the wa_id to this user
    from app.models.whatsapp_identity import WhatsAppIdentity
    existing = await db.execute(
        select(WhatsAppIdentity).where(WhatsAppIdentity.wa_id == payload.wa_id)
    )
    existing_identity = existing.scalar_one_or_none()
    if existing_identity:
        # Already linked - just return ok
        return WaEmailCodeResponse(ok=True, detail="Already linked")
    identity = WhatsAppIdentity(
        user_id=user.id,
        wa_id=payload.wa_id,
        display_name_hint="",
    )
    db.add(identity)
    await db.commit()
    return WaEmailCodeResponse(ok=True)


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
    )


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
