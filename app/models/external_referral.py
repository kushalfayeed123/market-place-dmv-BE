"""External referral — one row per external store result shown to a user.

Created when the agent shows external (non-Markto) search results. Clicks are
tracked through the public /r/{short_code} redirect, which increments
click_count and sets first_clicked_at. target_url is validated http/https and
is never taken from a request parameter, preventing open-redirect abuse.
"""

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from app.db.base import BaseModel
from app.db.types import UUID


class ExternalReferral(BaseModel):
    __tablename__ = "external_referrals"

    # Random URL-safe code used in /r/{short_code} tracked links.
    short_code = Column(String(16), nullable=False, unique=True, index=True)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # SHA-256 hash of the wa_id (nullable for web users).
    wa_id_hash = Column(String(64), nullable=True, index=True)
    session_id = Column(String(64), nullable=True, index=True)
    correlation_id = Column(String(64), nullable=True, index=True)
    # VARCHAR(255): indexed column — MySQL cannot index TEXT without a prefix length
    query_text = Column(String(255), nullable=False)
    store_name = Column(String(255), nullable=False)
    store_domain = Column(String(255), nullable=False, index=True)
    product_title = Column(Text, nullable=True)
    # Validated http/https URL of the external page.
    target_url = Column(Text, nullable=False)
    # Raw price text from the search result — never treated as authoritative.
    price_text = Column(String(100), nullable=True)
    search_provider = Column(String(50), nullable=False)
    result_rank = Column(Integer, nullable=False, default=0)
    shown_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    first_clicked_at = Column(DateTime(timezone=True), nullable=True)
    click_count = Column(Integer, nullable=False, default=0)

    __table_args__ = (
        Index("idx_ext_ref_short_code", short_code),
        Index("idx_ext_ref_domain", store_domain),
        Index("idx_ext_ref_query", query_text),
        Index("idx_ext_ref_user", user_id),
        UniqueConstraint("short_code", name="uq_external_referrals_short_code"),
    )

    def __repr__(self):
        return (
            f"<ExternalReferral(id={self.id}, short_code={self.short_code}, "
            f"store_domain={self.store_domain}, clicks={self.click_count})>"
        )
