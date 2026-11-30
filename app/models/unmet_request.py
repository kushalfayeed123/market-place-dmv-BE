"""Unmet request — one row per catalogue miss (a search that found no Markto
product and was handed off to external search, or an explicit 'not available'
report). Used to measure real demand and prioritise merchant recruitment.
"""

from sqlalchemy import Column, ForeignKey, Index, Integer, String, Text

from app.db.base import BaseModel
from app.db.types import UUID


class UnmetRequest(BaseModel):
    __tablename__ = "unmet_requests"

    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    wa_id_hash = Column(String(64), nullable=True, index=True)
    session_id = Column(String(64), nullable=True)
    # VARCHAR(255): indexed column — MySQL cannot index TEXT without a prefix length
    query_text = Column(String(255), nullable=False, index=True)
    # How many external results were shown in response (0 if none).
    external_results_count = Column(Integer, nullable=False, default=0)

    __table_args__ = (
        Index("idx_unmet_requests_user", user_id),
        Index("idx_unmet_requests_query", query_text),
    )

    def __repr__(self):
        return f"<UnmetRequest(id={self.id}, query={self.query_text[:40]!r})>"
