"""WhatsApp identity — links a WhatsApp number (wa_id) to a user account.

The wa_id is stored normalised (E.164 digits only). Lookups are by wa_id;
key names in Redis use a SHA-256 hash of the number, never the raw number.
"""

from sqlalchemy import Column, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.sql import func

from app.db.base import BaseModel
from app.db.types import UUID


class WhatsAppIdentity(BaseModel):
    __tablename__ = "whatsapp_identities"

    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Normalised E.164 digits, e.g. "2348012345678". Unique — one WhatsApp
    # number maps to at most one account.
    wa_id = Column(String(20), nullable=False, unique=True, index=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    # WhatsApp profile name, only ever a suggestion during onboarding.
    display_name_hint = Column(String(255), nullable=True)
    opted_out_at = Column(DateTime(timezone=True), nullable=True)
    last_inbound_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("idx_wa_identities_user", user_id),
        UniqueConstraint("wa_id", name="uq_whatsapp_identities_wa_id"),
    )

    def __repr__(self):
        return f"<WhatsAppIdentity(id={self.id}, user_id={self.user_id}, wa_id={self.wa_id[-4:]}>"
