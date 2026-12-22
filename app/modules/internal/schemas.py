"""Pydantic schemas for the /internal/* service endpoints."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


# ── WhatsApp identity ──────────────────────────────────────────────────────

class WaIdentityLookupRequest(BaseModel):
    wa_id: str = Field(..., description="Normalised E.164 digits, e.g. 2348012345678")


class WaIdentityLookupResponse(BaseModel):
    found: bool
    user_id: Optional[str] = None
    role: Optional[str] = None
    merchant_id: Optional[str] = None
    opted_out: bool = False


class WaRegisterRequest(BaseModel):
    wa_id: str
    email: str
    first_name: str
    last_name: str = ""
    role: str = "buyer"  # buyer | merchant_owner
    display_name_hint: Optional[str] = None
    dry_run: bool = False  # probe mode: check conflicts without creating


class WaRegisterResponse(BaseModel):
    user_id: str
    created: bool  # False when the wa_id already had an identity (idempotent)


class WaEmailCodeSendRequest(BaseModel):
    wa_id: str
    email: str


class WaEmailCodeVerifyRequest(BaseModel):
    wa_id: str
    email: str
    code: str


class WaEmailCodeResponse(BaseModel):
    ok: bool
    detail: Optional[str] = None


class WaLinkRequest(BaseModel):
    """Link a WhatsApp number to an EXISTING web account after the email
    verification code has been confirmed.  The caller (gateway) must have
    verified the code via /whatsapp/email-code/verify first."""
    wa_id: str
    email: str
    display_name_hint: Optional[str] = None


class WaLinkResponse(BaseModel):
    user_id: str
    linked: bool  # True when a new identity row was created; False when already linked


class WaSessionTokenRequest(BaseModel):
    wa_id: str


class WaSessionTokenResponse(BaseModel):
    access_token: str
    expires_in: int  # seconds (~15 minutes)
    user_id: str
    role: str
    # Merchant id for this user (Merchant row with owner_user_id == user_id), if
    # any.  The gateway caches this on the session so merchant-scoped tools
    # always get the correct merchant id instead of a guessed/user id.
    merchant_id: Optional[str] = None


# ── Opt-out / forget-me ────────────────────────────────────────────────────

class WaOptOutRequest(BaseModel):
    wa_id: str


class WaOptOutResponse(BaseModel):
    ok: bool
    opted_out: Optional[bool] = None
    detail: Optional[str] = None


class WaForgetRequest(BaseModel):
    """Erase the WhatsApp link for a number: deletes the WhatsAppIdentity row
    and any pending OTP codes.  The user account itself is untouched (it can
    be deleted separately on the web)."""
    wa_id: str


class WaForgetResponse(BaseModel):
    ok: bool
    forgotten: bool = False
    detail: Optional[str] = None


# ── Communication logs ─────────────────────────────────────────────────────

class CommunicationLogCreate(BaseModel):
    channel: str = "whatsapp"
    direction: str  # inbound | outbound | system
    user_id: Optional[str] = None
    wa_id_hash: str
    session_id: str
    correlation_id: Optional[str] = None
    provider_message_id: Optional[str] = None
    message_type: str
    content: str = ""
    tool_name: Optional[str] = None
    order_id: Optional[str] = None
    delivery_status: Optional[str] = None


class CommunicationLogBatch(BaseModel):
    logs: list[CommunicationLogCreate]


class CommunicationLogResponse(BaseModel):
    id: str
    created_at: datetime


# ── Unmet requests ─────────────────────────────────────────────────────────

class UnmetRequestCreate(BaseModel):
    user_id: Optional[str] = None
    wa_id_hash: Optional[str] = None
    session_id: Optional[str] = None
    query_text: str
    external_results_count: int = 0


# ── External referrals ─────────────────────────────────────────────────────

class ExternalReferralCreate(BaseModel):
    user_id: Optional[str] = None
    wa_id_hash: Optional[str] = None
    session_id: Optional[str] = None
    correlation_id: Optional[str] = None
    query_text: str
    store_name: str
    store_domain: str
    product_title: Optional[str] = None
    target_url: str  # must be http/https
    price_text: Optional[str] = None
    search_provider: str
    result_rank: int = 0


class ExternalReferralBatch(BaseModel):
    referrals: list[ExternalReferralCreate]


class ExternalReferralCreated(BaseModel):
    short_code: str
    tracked_url: str
    result_rank: int
