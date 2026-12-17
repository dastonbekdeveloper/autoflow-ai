"""FastAPI routes for dual-mode webhook ingestion, operations API, DLQ replay, and dashboard."""

import json
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload
from starlette.datastructures import UploadFile

from app.core.config import Settings, get_settings
from app.core.exceptions import DocumentParsingError, PayloadValidationError
from app.models.database import check_db_health, get_db
from app.models.db_models import (
    AutomationEvent,
    DeadLetterRecord,
    EventCategory,
    EventStatus,
    NotificationLog,
)
from app.schemas.schemas import (
    DeadLetterResolveRequest,
    DeadLetterResponse,
    EventDetailResponse,
    EventSummaryResponse,
    HealthResponse,
    IncomingJSONPayload,
    MetricsResponse,
    NotificationLogResponse,
    ROIMetrics,
    WebhookIngestionResponse,
)
from app.services.document_parser import parse_uploaded_document
from app.services.pipeline import AutomationPipeline

logger = logging.getLogger(__name__)

APP_START_TIME = time.monotonic()
TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()


def get_pipeline(settings: Settings = Depends(get_settings)) -> AutomationPipeline:
    return AutomationPipeline(settings)


def _verify_webhook_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    settings: Settings = Depends(get_settings),
) -> None:
    """Enforce optional webhook API key authentication when WEBHOOK_API_KEY is configured."""
    expected = settings.webhook_api_key.strip()
    if expected and x_api_key != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_int_flag(value: Any, default: int = 0) -> int:
    try:
        return max(0, min(5, int(value)))
    except (TypeError, ValueError):
        return default


# ==============================================================================
# Core Webhook Ingestion Endpoint (Dual-Mode: JSON + Multipart File Upload)
# ==============================================================================


@router.post(
    "/webhook/incoming",
    response_model=WebhookIngestionResponse,
    tags=["Ingestion"],
    summary="Ingest raw JSON lead/support payloads OR uploaded PDF/text invoice documents",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": IncomingJSONPayload.model_json_schema(),
                },
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "source": {"type": "string", "default": "document_upload"},
                            "idempotency_key": {"type": "string"},
                            "external_id": {"type": "string"},
                            "sender_name": {"type": "string"},
                            "sender_email": {"type": "string"},
                            "company": {"type": "string"},
                            "notes": {"type": "string"},
                            "simulate_failure": {"type": "boolean", "default": False},
                            "simulate_transient_failures": {"type": "integer", "default": 0},
                        },
                        "required": ["file"],
                    }
                },
            },
        }
    },
)
async def webhook_incoming(
    request: Request,
    response: Response,
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    _: None = Depends(_verify_webhook_api_key),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    pipeline: AutomationPipeline = Depends(get_pipeline),
) -> WebhookIngestionResponse:
    """Unified webhook gateway handling both JSON payloads and multipart PDF/text uploads."""
    content_type = (request.headers.get("content-type") or "").lower()

    try:
        if "multipart/form-data" in content_type:
            result = await _handle_multipart_ingestion(
                request=request,
                db=db,
                settings=settings,
                pipeline=pipeline,
                header_idempotency_key=x_idempotency_key,
            )
        elif "application/json" in content_type or content_type == "":
            result = await _handle_json_ingestion(
                request=request,
                db=db,
                pipeline=pipeline,
                header_idempotency_key=x_idempotency_key,
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail=(
                    f"Unsupported Content-Type '{content_type}'. "
                    "Use 'application/json' for JSON payloads or 'multipart/form-data' for PDF/text uploads."
                ),
            )
    except DocumentParsingError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except PayloadValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    if result.duplicate:
        response.status_code = status.HTTP_200_OK
        response.headers["X-Idempotency-Replayed"] = "true"
    elif result.status == EventStatus.FAILED:
        # Accepted and safely quarantined into Dead-Letter Queue
        response.status_code = status.HTTP_202_ACCEPTED
        if result.dlq_id:
            response.headers["X-AutoFlow-DLQ-Id"] = result.dlq_id
    else:
        response.status_code = status.HTTP_201_CREATED

    return result


async def _handle_json_ingestion(
    *,
    request: Request,
    db: Session,
    pipeline: AutomationPipeline,
    header_idempotency_key: str | None,
) -> WebhookIngestionResponse:
    raw_bytes = await request.body()
    if not raw_bytes or not raw_bytes.strip():
        raise PayloadValidationError("Request body is empty. Provide a valid JSON payload.")

    try:
        parsed_json = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PayloadValidationError(f"Malformed JSON payload: {exc}") from exc

    if not isinstance(parsed_json, dict):
        raise PayloadValidationError("JSON payload root must be a JSON object.")

    try:
        payload = IncomingJSONPayload.model_validate(parsed_json)
    except ValidationError as exc:
        raise PayloadValidationError(f"Payload schema validation failed: {exc}") from exc

    normalized_text = payload.to_normalized_text()
    if not normalized_text:
        raise PayloadValidationError(
            "JSON payload contains no extractable text fields (provide message, body, text, or subject)."
        )

    # Canonical sorted serialization ensures key-order differences still deduplicate accurately
    canonical_json_str = json.dumps(parsed_json, sort_keys=True, ensure_ascii=False)
    metadata: dict[str, Any] = dict(payload.metadata)
    if payload.sender_name:
        metadata.setdefault("sender_name", payload.sender_name)
    if payload.sender_email:
        metadata.setdefault("sender_email", payload.sender_email)
    if payload.company:
        metadata.setdefault("company", payload.company)

    return await pipeline.ingest_and_process(
        db,
        source=payload.source,
        content_type="json",
        raw_payload=canonical_json_str,
        raw_bytes_for_hash=canonical_json_str.encode("utf-8"),
        extracted_text=normalized_text,
        filename=None,
        header_idempotency_key=header_idempotency_key,
        payload_idempotency_key=payload.idempotency_key,
        external_id=payload.external_id,
        metadata=metadata,
        simulate_failure=payload.simulate_failure,
        simulate_transient_failures=payload.simulate_transient_failures,
    )


async def _handle_multipart_ingestion(
    *,
    request: Request,
    db: Session,
    settings: Settings,
    pipeline: AutomationPipeline,
    header_idempotency_key: str | None,
) -> WebhookIngestionResponse:
    form = await request.form()
    uploaded = form.get("file")
    if not isinstance(uploaded, UploadFile):
        raise PayloadValidationError(
            "Multipart request must include a 'file' field containing a PDF or text document."
        )

    file_bytes = await uploaded.read()
    parsed_doc = parse_uploaded_document(
        filename=uploaded.filename or "document.txt",
        file_bytes=file_bytes,
        max_size_bytes=settings.max_upload_size_bytes,
        declared_content_type=uploaded.content_type,
    )

    source = str(form.get("source") or "document_upload").strip()[:64] or "document_upload"
    payload_key = str(form.get("idempotency_key") or "").strip() or None
    external_id = str(form.get("external_id") or "").strip() or None
    notes = str(form.get("notes") or "").strip()
    sender_name = str(form.get("sender_name") or "").strip() or None
    sender_email = str(form.get("sender_email") or "").strip() or None
    company = str(form.get("company") or "").strip() or None
    simulate_failure = _parse_bool_flag(form.get("simulate_failure"))
    simulate_transient = _parse_int_flag(form.get("simulate_transient_failures"), 0)

    metadata: dict[str, Any] = {
        "filename": parsed_doc.filename,
        "page_count": parsed_doc.page_count,
        "size_bytes": parsed_doc.size_bytes,
    }
    if sender_name:
        metadata["sender_name"] = sender_name
    if sender_email:
        metadata["sender_email"] = sender_email
    if company:
        metadata["company"] = company

    combined_text = parsed_doc.text
    if notes:
        combined_text = f"Submission Notes: {notes}\n\n{combined_text}"

    raw_payload_record = json.dumps(
        {
            "filename": parsed_doc.filename,
            "content_type": parsed_doc.content_type,
            "page_count": parsed_doc.page_count,
            "size_bytes": parsed_doc.size_bytes,
            "source": source,
            "notes": notes or None,
            "metadata": metadata,
            "extracted_preview": combined_text[:2000],
        },
        ensure_ascii=False,
    )

    return await pipeline.ingest_and_process(
        db,
        source=source,
        content_type=parsed_doc.content_type,
        raw_payload=raw_payload_record,
        raw_bytes_for_hash=file_bytes,
        extracted_text=combined_text,
        filename=parsed_doc.filename,
        header_idempotency_key=header_idempotency_key,
        payload_idempotency_key=payload_key,
        external_id=external_id,
        metadata=metadata,
        simulate_failure=simulate_failure,
        simulate_transient_failures=simulate_transient,
    )


# ==============================================================================
# Operations, Observability, DLQ & Metrics Endpoints
# ==============================================================================


@router.get("/health", response_model=HealthResponse, tags=["System"])
def health_check(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    pipeline: AutomationPipeline = Depends(get_pipeline),
) -> HealthResponse:
    """Liveness and readiness probe verifying DB connectivity and active integrations."""
    db_ok = check_db_health(db)
    return HealthResponse(
        status="healthy" if db_ok else "degraded",
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
        database_connected=db_ok,
        ai_provider=settings.resolved_ai_provider,
        notification_mode=pipeline.notifier.mode,  # type: ignore[arg-type]
        uptime_seconds=round(time.monotonic() - APP_START_TIME, 2),
    )


@router.get("/api/metrics", response_model=MetricsResponse, tags=["Observability"])
def get_metrics(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MetricsResponse:
    """Live operational KPIs, category breakdowns, ROI calculations, and recent events."""
    total_events = db.execute(select(func.count(AutomationEvent.id))).scalar() or 0

    status_rows = db.execute(
        select(AutomationEvent.status, func.count(AutomationEvent.id)).group_by(
            AutomationEvent.status
        )
    ).all()
    status_breakdown = {s.value: 0 for s in EventStatus}
    for st, count in status_rows:
        status_breakdown[st] = count

    successful = status_breakdown[EventStatus.SUCCESS.value]
    failed = status_breakdown[EventStatus.FAILED.value]
    pending_or_retrying = (
        status_breakdown[EventStatus.PENDING.value] + status_breakdown[EventStatus.RETRYING.value]
    )
    success_rate = round((successful / total_events) * 100.0, 1) if total_events > 0 else 100.0

    avg_latency = (
        db.execute(
            select(func.avg(AutomationEvent.processing_time_ms)).where(
                AutomationEvent.processing_time_ms.is_not(None)
            )
        ).scalar()
        or 0.0
    )

    high_urgency_count = (
        db.execute(
            select(func.count(AutomationEvent.id)).where(AutomationEvent.urgency_score >= 8)
        ).scalar()
        or 0
    )

    total_tracked_value = (
        db.execute(
            select(func.coalesce(func.sum(AutomationEvent.amount), 0.0)).where(
                AutomationEvent.status == EventStatus.SUCCESS.value,
                AutomationEvent.amount.is_not(None),
            )
        ).scalar()
        or 0.0
    )

    category_rows = db.execute(
        select(AutomationEvent.category, func.count(AutomationEvent.id))
        .where(AutomationEvent.category.is_not(None))
        .group_by(AutomationEvent.category)
    ).all()
    category_breakdown = {c.value: 0 for c in EventCategory}
    for cat, count in category_rows:
        category_breakdown[cat] = count

    open_dlq_count = (
        db.execute(
            select(func.count(DeadLetterRecord.id)).where(DeadLetterRecord.resolved.is_(False))
        ).scalar()
        or 0
    )

    total_notifications = db.execute(select(func.count(NotificationLog.id))).scalar() or 0

    recent_rows = (
        db.execute(
            select(AutomationEvent).order_by(AutomationEvent.created_at.desc()).limit(25)
        )
        .scalars()
        .all()
    )

    hours_saved = round((successful * settings.minutes_saved_per_event) / 60.0, 2)
    cost_savings = round(hours_saved * settings.hourly_labor_rate_usd, 2)

    return MetricsResponse(
        total_events=total_events,
        successful_events=successful,
        failed_events=failed,
        pending_or_retrying_events=pending_or_retrying,
        success_rate_pct=success_rate,
        avg_processing_time_ms=round(float(avg_latency), 1),
        high_urgency_count=high_urgency_count,
        total_tracked_value_usd=round(float(total_tracked_value), 2),
        open_dlq_count=open_dlq_count,
        total_notifications_sent=total_notifications,
        category_breakdown=category_breakdown,
        status_breakdown=status_breakdown,
        ai_provider_active=settings.resolved_ai_provider,
        roi=ROIMetrics(
            minutes_saved_per_event=settings.minutes_saved_per_event,
            hourly_labor_rate_usd=settings.hourly_labor_rate_usd,
            total_hours_saved=hours_saved,
            estimated_cost_savings_usd=cost_savings,
        ),
        recent_events=[EventSummaryResponse.model_validate(row) for row in recent_rows],
    )


@router.get("/api/events", response_model=list[EventSummaryResponse], tags=["Events"])
def list_events(
    event_status: EventStatus | None = Query(default=None, alias="status"),
    category: EventCategory | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[EventSummaryResponse]:
    """List ingested events with optional filtering by status and category."""
    stmt = select(AutomationEvent).order_by(AutomationEvent.created_at.desc())
    if event_status is not None:
        stmt = stmt.where(AutomationEvent.status == event_status.value)
    if category is not None:
        stmt = stmt.where(AutomationEvent.category == category.value)
    stmt = stmt.limit(limit).offset(offset)
    rows = db.execute(stmt).scalars().all()
    return [EventSummaryResponse.model_validate(row) for row in rows]


@router.get("/api/events/{event_id}", response_model=EventDetailResponse, tags=["Events"])
def get_event_detail(
    event_id: str,
    db: Session = Depends(get_db),
) -> EventDetailResponse:
    """Retrieve complete event record including structured extraction, drafted reply, and audit logs."""
    stmt = (
        select(AutomationEvent)
        .options(
            selectinload(AutomationEvent.audit_logs),
            selectinload(AutomationEvent.notifications),
        )
        .where(AutomationEvent.id == event_id)
    )
    event = db.execute(stmt).scalar_one_or_none()
    if event is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found.")
    return EventDetailResponse.model_validate(event)


@router.post(
    "/api/events/{event_id}/reprocess",
    response_model=WebhookIngestionResponse,
    tags=["Events"],
)
async def reprocess_event(
    event_id: str,
    db: Session = Depends(get_db),
    pipeline: AutomationPipeline = Depends(get_pipeline),
) -> WebhookIngestionResponse:
    """Manually replay an event through the extraction and notification pipeline."""
    event = db.get(AutomationEvent, event_id)
    if event is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found.")
    return await pipeline.reprocess_event(db, event, clear_fault_simulation=True)


@router.get("/api/dlq", response_model=list[DeadLetterResponse], tags=["Dead-Letter Queue"])
def list_dlq_records(
    include_resolved: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[DeadLetterResponse]:
    """List quarantined payloads in the Dead-Letter Queue awaiting operator triage."""
    stmt = select(DeadLetterRecord).order_by(DeadLetterRecord.created_at.desc())
    if not include_resolved:
        stmt = stmt.where(DeadLetterRecord.resolved.is_(False))
    rows = db.execute(stmt.limit(limit)).scalars().all()
    return [DeadLetterResponse.model_validate(r) for r in rows]


@router.post(
    "/api/dlq/{dlq_id}/resolve",
    response_model=DeadLetterResponse,
    tags=["Dead-Letter Queue"],
)
async def resolve_dlq_record(
    dlq_id: str,
    body: DeadLetterResolveRequest,
    db: Session = Depends(get_db),
    pipeline: AutomationPipeline = Depends(get_pipeline),
) -> DeadLetterResponse:
    """Mark a Dead-Letter Queue entry as resolved, optionally replaying the failed event."""
    record = db.get(DeadLetterRecord, dlq_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DLQ record not found.")

    if body.reprocess:
        event = db.get(AutomationEvent, record.event_id)
        if event is not None:
            await pipeline.reprocess_event(db, event, clear_fault_simulation=True)
            db.refresh(record)

    if not record.resolved:
        pipeline.dlq_service.mark_resolved(db, record, body.resolution_notes)
        db.commit()
        db.refresh(record)

    return DeadLetterResponse.model_validate(record)


@router.get(
    "/api/notifications",
    response_model=list[NotificationLogResponse],
    tags=["Notifications"],
)
def list_notifications(
    channel: str | None = Query(default=None, pattern="^(slack|telegram)$"),
    limit: int = Query(default=40, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[NotificationLogResponse]:
    """List recent Slack and Telegram webhook deliveries (live or simulated)."""
    stmt = select(NotificationLog).order_by(NotificationLog.created_at.desc())
    if channel:
        stmt = stmt.where(NotificationLog.channel == channel)
    rows = db.execute(stmt.limit(limit)).scalars().all()
    return [NotificationLogResponse.model_validate(r) for r in rows]


# ==============================================================================
# Lightweight Single-Page Operations Dashboard (Tailwind CSS)
# ==============================================================================


@router.get("/", include_in_schema=False)
def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)


@router.get("/dashboard", response_class=HTMLResponse, tags=["Dashboard"])
def dashboard_page(
    request: Request,
    settings: Settings = Depends(get_settings),
    pipeline: AutomationPipeline = Depends(get_pipeline),
) -> HTMLResponse:
    """Serve the live Tailwind CSS single-page operations and monitoring dashboard."""
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "app_name": settings.app_name,
            "app_version": settings.app_version,
            "ai_provider": settings.resolved_ai_provider.upper(),
            "notification_mode": pipeline.notifier.mode.upper(),
        },
    )
