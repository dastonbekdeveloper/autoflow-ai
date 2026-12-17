"""Dead-Letter Queue (DLQ) service writing failed payloads to both SQL and NDJSON storage."""

import json
import logging
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.db_models import DeadLetterRecord

logger = logging.getLogger(__name__)


class DeadLetterService:
    """Captures exhausted or unrecoverable payloads for operator review and safe replay."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def record_failure(
        self,
        db: Session,
        *,
        event_id: str,
        idempotency_key: str,
        source: str,
        raw_payload: str,
        error: Exception,
        attempts: int,
    ) -> DeadLetterRecord:
        """Persist a failed payload to the dead_letter_queue table and mirror it to NDJSON."""
        stack_trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        record = DeadLetterRecord(
            event_id=event_id,
            idempotency_key=idempotency_key,
            source=source,
            raw_payload=raw_payload,
            error_type=type(error).__name__,
            error_message=str(error),
            stack_trace=stack_trace,
            attempts=attempts,
            resolved=False,
        )
        db.add(record)
        db.flush()

        self._append_to_file(
            {
                "dlq_id": record.id,
                "event_id": event_id,
                "idempotency_key": idempotency_key,
                "source": source,
                "error_type": record.error_type,
                "error_message": record.error_message,
                "attempts": attempts,
                "raw_payload": raw_payload,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        logger.error(
            "Event %s quarantined in Dead-Letter Queue (dlq_id=%s, attempts=%d)",
            event_id,
            record.id,
            attempts,
            extra={"event_id": event_id, "stage": "DLQ"},
        )
        return record

    def mark_resolved(
        self,
        db: Session,
        record: DeadLetterRecord,
        notes: str,
    ) -> DeadLetterRecord:
        """Mark a quarantined DLQ record as resolved with operator notes."""
        record.resolved = True
        record.resolved_at = datetime.now(timezone.utc)
        record.resolution_notes = notes
        db.add(record)
        db.flush()
        return record

    def _append_to_file(self, entry: dict[str, Any]) -> None:
        """Mirror DLQ entries to an append-only NDJSON file for off-DB incident triage."""
        dlq_path: Path = self._settings.dlq_file_path
        try:
            dlq_path.parent.mkdir(parents=True, exist_ok=True)
            with dlq_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        except OSError as exc:
            logger.warning("Failed to mirror DLQ entry to %s: %s", dlq_path, exc)
