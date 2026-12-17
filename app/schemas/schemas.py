"""Pydantic v2 schemas for API contracts, structured AI output, and dashboard metrics."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.db_models import EventCategory, EventStatus


class ExtractedData(BaseModel):
    """Structured extraction contract enforced across OpenAI, Anthropic, and Mock providers."""

    name: str | None = Field(default=None, description="Primary contact or sender full name.")
    company: str | None = Field(default=None, description="Company or vendor organization name.")
    email: str | None = Field(default=None, description="Contact email address.")
    budget_or_amount: float | None = Field(
        default=None,
        ge=0,
        description="Estimated deal budget or invoice total amount in numeric form.",
    )
    currency: str = Field(default="USD", max_length=8, description="ISO 4217 currency code.")
    invoice_number: str | None = Field(
        default=None, description="Invoice reference identifier (e.g., INV-2026-0412)."
    )
    due_date: str | None = Field(
        default=None, description="Payment due date or target deadline (YYYY-MM-DD when known)."
    )
    urgency_score: int = Field(
        ...,
        ge=1,
        le=10,
        description="Operational priority score from 1 (low) to 10 (critical/immediate action).",
    )
    category: EventCategory = Field(
        ..., description="Business workflow classification for downstream routing."
    )
    confidence: float = Field(
        default=0.92,
        ge=0.0,
        le=1.0,
        description="Extraction confidence score between 0.0 and 1.0.",
    )
    summary: str = Field(..., min_length=5, description="Executive 1-2 sentence summary.")
    action_items: list[str] = Field(
        default_factory=list, description="Recommended immediate operational next steps."
    )
    drafted_reply: str = Field(
        ..., min_length=10, description="Personalized, context-aware reply ready for review/send."
    )

    @field_validator("currency", mode="before")
    @classmethod
    def _normalize_currency(cls, value: Any) -> str:
        if not value or not isinstance(value, str):
            return "USD"
        return value.strip().upper()[:8]


class IncomingJSONPayload(BaseModel):
    """Flexible webhook payload schema accommodating CRM, webform, email, and n8n JSON bodies."""

    model_config = ConfigDict(extra="allow")

    source: str = Field(default="webhook_json", max_length=64)
    idempotency_key: str | None = Field(default=None, max_length=128)
    external_id: str | None = Field(default=None, max_length=128)
    subject: str | None = Field(default=None, max_length=300)
    message: str | None = Field(default=None)
    body: str | None = Field(default=None)
    text: str | None = Field(default=None)
    sender_name: str | None = Field(default=None, max_length=128)
    sender_email: str | None = Field(default=None, max_length=255)
    company: str | None = Field(default=None, max_length=150)
    metadata: dict[str, Any] = Field(default_factory=dict)

    # Fault-injection controls for live reliability & DLQ demonstrations/testing
    simulate_failure: bool = Field(
        default=False,
        description="If true, forces a transient AI error on every attempt to demonstrate retry + DLQ.",
    )
    simulate_transient_failures: int = Field(
        default=0,
        ge=0,
        le=5,
        description="Fail N initial attempts transiently before succeeding to demonstrate backoff recovery.",
    )

    def to_normalized_text(self) -> str:
        """Flatten structured and arbitrary JSON fields into clean prompt-ready text."""
        parts: list[str] = []
        if self.subject:
            parts.append(f"Subject: {self.subject}")
        if self.sender_name:
            parts.append(f"From Name: {self.sender_name}")
        if self.sender_email:
            parts.append(f"From Email: {self.sender_email}")
        if self.company:
            parts.append(f"Company: {self.company}")

        content = self.message or self.body or self.text
        if content:
            parts.append(f"\nMessage:\n{content}")

        if self.metadata:
            meta_lines = [f"{k}: {v}" for k, v in self.metadata.items() if v is not None]
            if meta_lines:
                parts.append("\nMetadata:\n" + "\n".join(meta_lines))

        if self.model_extra:
            extra_lines = [f"{k}: {v}" for k, v in self.model_extra.items() if v is not None]
            if extra_lines:
                parts.append("\nAdditional Fields:\n" + "\n".join(extra_lines))

        return "\n".join(parts).strip()


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    stage: str
    level: str
    message: str
    details: dict[str, Any] | None = None
    created_at: datetime


class NotificationLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    event_id: str
    channel: str
    status: str
    payload: dict[str, Any]
    response_code: int | None = None
    error_message: str | None = None
    created_at: datetime


class EventSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    idempotency_key: str
    source: str
    content_type: str
    filename: str | None = None
    status: EventStatus
    category: EventCategory | None = None
    extracted_data: dict[str, Any] | None = None
    urgency_score: int | None = None
    amount: float | None = None
    currency: str
    ai_provider: str | None = None
    retry_count: int
    processing_time_ms: int | None = None
    error_message: str | None = None
    created_at: datetime
    processed_at: datetime | None = None


class EventDetailResponse(EventSummaryResponse):
    raw_payload: str
    extracted_text: str | None = None
    drafted_reply: str | None = None
    ai_model: str | None = None
    updated_at: datetime
    audit_logs: list[AuditLogResponse] = Field(default_factory=list)
    notifications: list[NotificationLogResponse] = Field(default_factory=list)


class WebhookIngestionResponse(BaseModel):
    event_id: str
    idempotency_key: str
    status: EventStatus
    duplicate: bool = False
    category: EventCategory | None = None
    extracted_data: ExtractedData | None = None
    drafted_reply: str | None = None
    ai_provider: str | None = None
    retry_count: int = 0
    processing_time_ms: int | None = None
    notifications_dispatched: int = 0
    error_message: str | None = None
    dlq_id: str | None = None


class DeadLetterResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    event_id: str
    idempotency_key: str
    source: str
    raw_payload: str
    error_type: str
    error_message: str
    attempts: int
    resolved: bool
    resolved_at: datetime | None = None
    resolution_notes: str | None = None
    created_at: datetime


class DeadLetterResolveRequest(BaseModel):
    resolution_notes: str = Field(
        default="Reviewed and resolved by operations team.", max_length=500
    )
    reprocess: bool = Field(
        default=False, description="If true, immediately replays the failed event through the pipeline."
    )


class ROIMetrics(BaseModel):
    minutes_saved_per_event: float
    hourly_labor_rate_usd: float
    total_hours_saved: float
    estimated_cost_savings_usd: float


class MetricsResponse(BaseModel):
    total_events: int
    successful_events: int
    failed_events: int
    pending_or_retrying_events: int
    success_rate_pct: float
    avg_processing_time_ms: float
    high_urgency_count: int
    total_tracked_value_usd: float
    open_dlq_count: int
    total_notifications_sent: int
    category_breakdown: dict[str, int]
    status_breakdown: dict[str, int]
    ai_provider_active: Literal["openai", "anthropic", "mock"]
    roi: ROIMetrics
    recent_events: list[EventSummaryResponse]


class HealthResponse(BaseModel):
    status: Literal["healthy", "degraded"]
    app_name: str
    version: str
    environment: str
    database_connected: bool
    ai_provider: Literal["openai", "anthropic", "mock"]
    notification_mode: Literal["live", "hybrid", "simulator"]
    uptime_seconds: float
