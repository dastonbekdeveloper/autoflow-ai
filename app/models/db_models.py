"""SQLAlchemy 2.0 ORM models for events, audit logs, dead-letter queue, and notifications."""

import enum
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.database import Base


def utc_now() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class EventStatus(str, enum.Enum):
    PENDING = "PENDING"
    RETRYING = "RETRYING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class EventCategory(str, enum.Enum):
    SALES_LEAD = "SALES_LEAD"
    INVOICE_PROCESSING = "INVOICE_PROCESSING"
    SUPPORT_TICKET = "SUPPORT_TICKET"
    GENERAL_INQUIRY = "GENERAL_INQUIRY"


class AuditStage(str, enum.Enum):
    INGESTION = "INGESTION"
    IDEMPOTENCY = "IDEMPOTENCY"
    DOCUMENT_PARSE = "DOCUMENT_PARSE"
    AI_EXTRACTION = "AI_EXTRACTION"
    RETRY = "RETRY"
    NOTIFICATION = "NOTIFICATION"
    DLQ = "DLQ"
    REPROCESS = "REPROCESS"


class AutomationEvent(Base):
    """Primary record representing every webhook JSON payload or uploaded document."""

    __tablename__ = "automation_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    source: Mapped[str] = mapped_column(String(64), nullable=False, default="api", index=True)
    content_type: Mapped[str] = mapped_column(String(32), nullable=False, default="json")
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)

    raw_payload: Mapped[str] = mapped_column(Text, nullable=False)
    extracted_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=EventStatus.PENDING.value, index=True
    )
    category: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)

    extracted_data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    drafted_reply: Mapped[str | None] = mapped_column(Text, nullable=True)

    urgency_score: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")

    ai_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ai_model: Mapped[str | None] = mapped_column(String(64), nullable=True)

    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processing_time_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    audit_logs: Mapped[list["AuditLog"]] = relationship(
        back_populates="event",
        cascade="all, delete-orphan",
        order_by="AuditLog.id.asc()",
    )
    notifications: Mapped[list["NotificationLog"]] = relationship(
        back_populates="event",
        cascade="all, delete-orphan",
        order_by="NotificationLog.created_at.desc()",
    )
    dlq_records: Mapped[list["DeadLetterRecord"]] = relationship(
        back_populates="event",
        cascade="all, delete-orphan",
        order_by="DeadLetterRecord.created_at.desc()",
    )

    __table_args__ = (
        Index("ix_events_status_created", "status", "created_at"),
        Index("ix_events_category_urgency", "category", "urgency_score"),
    )


class AuditLog(Base):
    """Immutable step-by-step operational trace for compliance and debugging."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("automation_events.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    event: Mapped["AutomationEvent"] = relationship(back_populates="audit_logs")


class DeadLetterRecord(Base):
    """Failed payloads quarantined after retry exhaustion for operator triage and replay."""

    __tablename__ = "dead_letter_queue"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    event_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("automation_events.id", ondelete="CASCADE"), nullable=False, index=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload: Mapped[str] = mapped_column(Text, nullable=False)
    error_type: Mapped[str] = mapped_column(String(128), nullable=False)
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    stack_trace: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    event: Mapped["AutomationEvent"] = relationship(back_populates="dlq_records")


class NotificationLog(Base):
    """Audit record of outbound Slack/Telegram webhook deliveries (live or simulated)."""

    __tablename__ = "notification_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    event_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("automation_events.id", ondelete="CASCADE"), nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # SENT | SIMULATED | FAILED
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    event: Mapped["AutomationEvent"] = relationship(back_populates="notifications")
