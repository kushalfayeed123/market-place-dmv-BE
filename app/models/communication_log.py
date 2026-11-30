"""Communication log — every inbound and outbound message, tool call and
confirmation is recorded here for audit, debugging and operator dashboards.

The content field is sanitised by the caller: no tokens, no raw card data,
no audio. Phone numbers are stored only as a SHA-256 hash (wa_id_hash).
"""

from enum import Enum as PyEnum

from sqlalchemy import Column, ForeignKey, Index, String, Text

from app.db.base import BaseModel
from app.db.types import UUID


class CommunicationDirection(PyEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"
    SYSTEM = "system"


class CommunicationType(PyEnum):
    TEXT = "text"
    AUDIO = "audio"
    IMAGE = "image"
    INTERACTIVE = "interactive"
    TOOL_CALL = "tool_call"
    CONFIRMATION = "confirmation"
    STATUS = "status"


class CommunicationLog(BaseModel):
    __tablename__ = "communication_logs"

    # The user who sent/received the message (nullable for system messages).
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # SHA-256 hash of the wa_id — never store the raw phone number.
    wa_id_hash = Column(String(64), nullable=False, index=True)
    # Gateway session the message belonged to.
    session_id = Column(String(64), nullable=False, index=True)
    # Correlation id ties together related events (tool call + result).
    correlation_id = Column(String(64), nullable=True, index=True)
    # Provider message id from Meta / gateway (unique per direction when set).
    provider_message_id = Column(String(128), nullable=True, index=True)
    direction = Column(String(20), nullable=False)  # inbound | outbound | system
    message_type = Column(String(50), nullable=False)  # text | audio | image | ...
    status = Column(String(20), nullable=False, default="ok")  # ok | failed | timeout
    # Sanitised content (JSON-encoded text payload for structured messages).
    # No server_default: MySQL rejects defaults on TEXT columns.
    content = Column(Text, nullable=False)
    # Tool name when this row records a tool call or its result.
    tool_name = Column(String(100), nullable=True)
    # Optional related entities for traceability.
    related_order_id = Column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True
    )
    related_payment_id = Column(
        UUID(as_uuid=True), ForeignKey("payment_transactions.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        Index("idx_comm_log_user", user_id),
        Index("idx_comm_log_wa", wa_id_hash),
        Index("idx_comm_log_correlation", correlation_id),
        Index("idx_comm_log_order", related_order_id),
    )

    def __repr__(self):
        return (
            f"<CommunicationLog(id={self.id}, direction={self.direction}, "
            f"message_type={self.message_type}, status={self.status})>"
        )
