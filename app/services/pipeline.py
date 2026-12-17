"""End-to-end event processing pipeline with idempotency, retries, audit trail, DLQ, and alerts."""

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import TransientExternalError
from app.core.retry import RetryPolicy, execute_with_retry
from app.models.db_models import (
    AuditLog,
    AuditStage,
    AutomationEvent,
    DeadLetterRecord,
    EventCategory,
    EventStatus,
)
from app.schemas.schemas import ExtractedData, WebhookIngestionResponse
from app.services.ai_extractor import AIExtractionService
from app.services.dlq import DeadLetterService
from app.services.idempotency import (
    compute_payload_hash,
    find_existing_event,
    resolve_idempotency_key,
)
from app.services.notifier import NotificationService

logger = logging.getLogger(__name__)


class AutomationPipeline:
    """Orchestrates ingestion, deduplication, AI extraction, backoff retries, DLQ, and alerting."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.ai_service = AIExtractionService(settings)
        self.dlq_service = DeadLetterService(settings)
        self.notifier = NotificationService(settings)

    async def ingest_and_process(
        self,
        db: Session,
        *,
        source: str,
        content_type: str,
        raw_payload: str,
        raw_bytes_for_hash: bytes,
        extracted_text: str,
        filename: str | None = None,
        header_idempotency_key: str | None = None,
        payload_idempotency_key: str | None = None,
        external_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        simulate_failure: bool = False,
        simulate_transient_failures: int = 0,
    ) -> WebhookIngestionResponse:
        """Process an incoming webhook payload or document with full fault-tolerance guarantees."""
        payload_hash = compute_payload_hash(raw_bytes_for_hash)
        idempotency_key = resolve_idempotency_key(
            header_key=header_idempotency_key,
            payload_key=payload_idempotency_key,
            external_id=external_id,
            source=source,
            payload_hash=payload_hash,
        )

        # 1. Idempotency Guard
        existing = find_existing_event(db, idempotency_key)
        if existing is not None:
            if existing.status in (
                EventStatus.SUCCESS.value,
                EventStatus.PENDING.value,
                EventStatus.RETRYING.value,
            ):
                self._add_audit(
                    db,
                    existing.id,
                    AuditStage.IDEMPOTENCY,
                    "INFO",
                    f"Duplicate delivery suppressed for idempotency_key '{idempotency_key}'.",
                    {"existing_status": existing.status},
                )
                db.commit()
                return self._build_response(existing, duplicate=True)

            # Previously FAILED event resubmitted with the same key -> safe replay
            event = existing
            event.status = EventStatus.PENDING.value
            event.error_message = None
            event.extracted_text = extracted_text
            event.raw_payload = raw_payload
            self._add_audit(
                db,
                event.id,
                AuditStage.REPROCESS,
                "INFO",
                "Resubmitted previously failed event; starting fresh processing attempt.",
                {"previous_retries": event.retry_count},
            )
            db.commit()
        else:
            # 2. Persist initial PENDING event before invoking external services
            event = AutomationEvent(
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                source=source,
                content_type=content_type,
                filename=filename,
                raw_payload=raw_payload,
                extracted_text=extracted_text,
                status=EventStatus.PENDING.value,
            )
            db.add(event)
            db.flush()

            self._add_audit(
                db,
                event.id,
                AuditStage.INGESTION,
                "INFO",
                f"Ingested {content_type.upper()} event from source '{source}'.",
                {
                    "idempotency_key": idempotency_key,
                    "payload_hash": payload_hash[:16],
                    "filename": filename,
                },
            )
            if filename:
                self._add_audit(
                    db,
                    event.id,
                    AuditStage.DOCUMENT_PARSE,
                    "INFO",
                    f"Extracted {len(extracted_text)} characters from '{filename}'.",
                    {"filename": filename, "char_count": len(extracted_text)},
                )
            db.commit()

        return await self._execute_processing(
            db,
            event,
            metadata=metadata,
            simulate_failure=simulate_failure,
            simulate_transient_failures=simulate_transient_failures,
        )

    async def reprocess_event(
        self,
        db: Session,
        event: AutomationEvent,
        *,
        clear_fault_simulation: bool = True,
    ) -> WebhookIngestionResponse:
        """Manually replay an existing event (e.g., from Dead-Letter Queue recovery)."""
        text = event.extracted_text or event.raw_payload
        if clear_fault_simulation:
            text = text.replace("SIMULATE_AI_FAILURE", "")
            event.extracted_text = text

        event.status = EventStatus.PENDING.value
        event.error_message = None
        event.retry_count = 0
        self._add_audit(
            db,
            event.id,
            AuditStage.REPROCESS,
            "INFO",
            "Operator triggered manual event replay.",
            {"clear_fault_simulation": clear_fault_simulation},
        )
        db.commit()

        parsed_meta: dict[str, Any] = {}
        try:
            raw_obj = json.loads(event.raw_payload)
            if isinstance(raw_obj, dict):
                parsed_meta = raw_obj.get("metadata", {}) or {}
        except (ValueError, TypeError):
            pass

        return await self._execute_processing(
            db,
            event,
            metadata=parsed_meta,
            simulate_failure=False,
            simulate_transient_failures=0,
        )

    async def _execute_processing(
        self,
        db: Session,
        event: AutomationEvent,
        *,
        metadata: dict[str, Any] | None = None,
        simulate_failure: bool = False,
        simulate_transient_failures: int = 0,
    ) -> WebhookIngestionResponse:
        """Run AI extraction with exponential backoff retries, update state, and notify."""
        start_time = time.perf_counter()
        policy = RetryPolicy(
            max_attempts=self._settings.retry_max_attempts,
            base_delay_seconds=self._settings.retry_base_delay_seconds,
            max_delay_seconds=self._settings.retry_max_delay_seconds,
            backoff_factor=self._settings.retry_backoff_factor,
        )
        attempt_tracker: dict[str, int] = {"count": 0}

        def _on_retry(attempt: int, max_attempts: int, delay: float, exc: Exception) -> None:
            event.status = EventStatus.RETRYING.value
            event.retry_count = attempt
            event.error_message = str(exc)
            self._add_audit(
                db,
                event.id,
                AuditStage.RETRY,
                "WARNING",
                f"AI extraction attempt {attempt}/{max_attempts} failed; retrying after {delay:.2f}s backoff.",
                {"attempt": attempt, "delay_seconds": delay, "error": str(exc)},
            )
            db.commit()

        async def _call_ai():
            return await self.ai_service.extract(
                event.extracted_text or event.raw_payload,
                source=event.source,
                filename=event.filename,
                metadata=metadata,
                simulate_failure=simulate_failure,
                simulate_transient_failures=simulate_transient_failures,
                attempt_tracker=attempt_tracker,
            )

        try:
            ai_result, retry_outcome = await execute_with_retry(
                _call_ai,
                policy=policy,
                retryable_exceptions=(TransientExternalError,),
                operation_name=f"ai_extract:{event.id}",
                on_retry=_on_retry,
            )
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - start_time) * 1000)
            attempts_used = max(1, attempt_tracker["count"])
            event.status = EventStatus.FAILED.value
            event.retry_count = attempts_used - 1
            event.processing_time_ms = elapsed_ms
            event.error_message = str(exc)

            dlq_record = self.dlq_service.record_failure(
                db,
                event_id=event.id,
                idempotency_key=event.idempotency_key,
                source=event.source,
                raw_payload=event.raw_payload,
                error=exc,
                attempts=attempts_used,
            )
            self._add_audit(
                db,
                event.id,
                AuditStage.DLQ,
                "ERROR",
                f"Processing failed after {attempts_used} attempt(s); quarantined to DLQ ({dlq_record.id}).",
                {"dlq_id": dlq_record.id, "error_type": type(exc).__name__, "error": str(exc)},
            )
            notif_logs = await self.notifier.notify_dlq_alert(
                db, event, dlq_id=dlq_record.id, error_message=str(exc)
            )
            db.commit()
            return self._build_response(
                event,
                duplicate=False,
                notifications_dispatched=len(notif_logs),
                dlq_id=dlq_record.id,
            )

        # Success Path
        extracted = ai_result.data
        elapsed_ms = int((time.perf_counter() - start_time) * 1000)

        event.status = EventStatus.SUCCESS.value
        event.category = extracted.category.value
        event.extracted_data = extracted.model_dump(mode="json")
        event.drafted_reply = extracted.drafted_reply
        event.urgency_score = extracted.urgency_score
        event.amount = extracted.budget_or_amount
        event.currency = extracted.currency
        event.ai_provider = ai_result.provider
        event.ai_model = ai_result.model
        event.retry_count = retry_outcome.attempts_used - 1
        event.processing_time_ms = elapsed_ms
        event.error_message = None
        event.processed_at = datetime.now(timezone.utc)

        self._add_audit(
            db,
            event.id,
            AuditStage.AI_EXTRACTION,
            "INFO",
            (
                f"Classified as {extracted.category.value} (urgency {extracted.urgency_score}/10) "
                f"via {ai_result.provider}/{ai_result.model} in {elapsed_ms}ms."
            ),
            {
                "category": extracted.category.value,
                "urgency_score": extracted.urgency_score,
                "confidence": extracted.confidence,
                "attempts_used": retry_outcome.attempts_used,
                "backoff_seconds": retry_outcome.total_backoff_seconds,
            },
        )

        # Auto-resolve any previously open DLQ records for this event upon successful replay
        open_dlq_stmt = select(DeadLetterRecord).where(
            DeadLetterRecord.event_id == event.id,
            DeadLetterRecord.resolved.is_(False),
        )
        for dlq_item in db.execute(open_dlq_stmt).scalars().all():
            self.dlq_service.mark_resolved(
                db, dlq_item, "Automatically resolved after successful event reprocessing."
            )

        # Dispatch outbound Slack & Telegram alerts
        notif_logs = await self.notifier.notify_processed_event(db, event, extracted)
        self._add_audit(
            db,
            event.id,
            AuditStage.NOTIFICATION,
            "INFO",
            f"Dispatched {len(notif_logs)} notification(s) ({', '.join(n.channel + ':' + n.status for n in notif_logs)}).",
            {"channels": [{"channel": n.channel, "status": n.status} for n in notif_logs]},
        )
        db.commit()

        return self._build_response(
            event,
            duplicate=False,
            extracted_override=extracted,
            notifications_dispatched=len(notif_logs),
        )

    @staticmethod
    def _add_audit(
        db: Session,
        event_id: str,
        stage: AuditStage,
        level: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        db.add(
            AuditLog(
                event_id=event_id,
                stage=stage.value,
                level=level,
                message=message,
                details=details,
            )
        )

    @staticmethod
    def _build_response(
        event: AutomationEvent,
        *,
        duplicate: bool,
        extracted_override: ExtractedData | None = None,
        notifications_dispatched: int = 0,
        dlq_id: str | None = None,
    ) -> WebhookIngestionResponse:
        extracted_model = extracted_override
        if extracted_model is None and event.extracted_data:
            extracted_model = ExtractedData.model_validate(event.extracted_data)

        return WebhookIngestionResponse(
            event_id=event.id,
            idempotency_key=event.idempotency_key,
            status=EventStatus(event.status),
            duplicate=duplicate,
            category=EventCategory(event.category) if event.category else None,
            extracted_data=extracted_model,
            drafted_reply=event.drafted_reply,
            ai_provider=event.ai_provider,
            retry_count=event.retry_count,
            processing_time_ms=event.processing_time_ms,
            notifications_dispatched=notifications_dispatched,
            error_message=event.error_message,
            dlq_id=dlq_id,
        )
