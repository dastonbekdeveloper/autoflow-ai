"""Startup demo seeder for ephemeral cloud deployments (e.g., Render Free Tier).

When AUTO_SEED_DEMO_DATA=true and the database has zero events, this service feeds the
sample JSON leads, support ticket, TXT/PDF invoices, retry-recovery, and DLQ demo payloads
through the real AutomationPipeline so the live dashboard is immediately populated.
"""

import json
import logging
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.database import SessionLocal
from app.models.db_models import AutomationEvent
from app.schemas.schemas import IncomingJSONPayload
from app.services.document_parser import parse_uploaded_document
from app.services.pipeline import AutomationPipeline

logger = logging.getLogger(__name__)

SAMPLE_DATA_DIR = Path(__file__).resolve().parent.parent.parent / "sample_data"

JSON_DEMO_FILES = (
    "lead_enterprise_saas.json",
    "lead_crm_retainer.json",
    "support_ticket_outage.json",
    "retry_recovery_demo.json",
    "failed_dlq_demo.json",
)

DOC_DEMO_FILES = (
    ("invoice_cloud_infrastructure.pdf", "application/pdf", "ap_invoice_portal"),
    ("invoice_overdue_legal.pdf", "application/pdf", "legal_billing"),
    ("invoice_consulting_services.txt", "text/plain", "email_attachment"),
)


async def seed_demo_data_if_empty(
    settings: Settings,
    db_override: Session | None = None,
) -> int:
    """Populate realistic demo events once when the database is empty.

    Returns the number of newly seeded events (0 if data already exists).
    """
    if not SAMPLE_DATA_DIR.exists():
        logger.warning("Sample data directory %s not found; skipping auto-seed.", SAMPLE_DATA_DIR)
        return 0

    owns_session = db_override is None
    db = db_override if db_override is not None else SessionLocal()

    try:
        existing_count = db.execute(select(func.count(AutomationEvent.id))).scalar() or 0
        if existing_count > 0:
            logger.info("Database already has %d event(s); skipping demo auto-seed.", existing_count)
            return 0

        # Use fast backoff delays during startup seeding so cloud containers boot instantaneously
        fast_seed_settings = settings.model_copy(
            update={
                "retry_base_delay_seconds": 0.02,
                "retry_max_delay_seconds": 0.05,
            }
        )
        pipeline = AutomationPipeline(fast_seed_settings)
        seeded = 0

        for filename in JSON_DEMO_FILES:
            path = SAMPLE_DATA_DIR / filename
            if not path.exists():
                continue
            raw_obj = json.loads(path.read_text(encoding="utf-8"))
            payload = IncomingJSONPayload.model_validate(raw_obj)
            canonical_str = json.dumps(raw_obj, sort_keys=True, ensure_ascii=False)
            metadata = dict(payload.metadata)
            if payload.sender_name:
                metadata.setdefault("sender_name", payload.sender_name)
            if payload.sender_email:
                metadata.setdefault("sender_email", payload.sender_email)
            if payload.company:
                metadata.setdefault("company", payload.company)

            await pipeline.ingest_and_process(
                db,
                source=payload.source,
                content_type="json",
                raw_payload=canonical_str,
                raw_bytes_for_hash=canonical_str.encode("utf-8"),
                extracted_text=payload.to_normalized_text(),
                filename=None,
                external_id=payload.external_id,
                metadata=metadata,
                simulate_failure=payload.simulate_failure,
                simulate_transient_failures=payload.simulate_transient_failures,
            )
            seeded += 1

        for filename, mime_type, source in DOC_DEMO_FILES:
            path = SAMPLE_DATA_DIR / filename
            if not path.exists():
                continue
            file_bytes = path.read_bytes()
            parsed = parse_uploaded_document(
                filename=filename,
                file_bytes=file_bytes,
                max_size_bytes=settings.max_upload_size_bytes,
                declared_content_type=mime_type,
            )
            raw_record = json.dumps(
                {
                    "filename": parsed.filename,
                    "content_type": parsed.content_type,
                    "page_count": parsed.page_count,
                    "size_bytes": parsed.size_bytes,
                    "source": source,
                    "extracted_preview": parsed.text[:2000],
                },
                ensure_ascii=False,
            )
            await pipeline.ingest_and_process(
                db,
                source=source,
                content_type=parsed.content_type,
                raw_payload=raw_record,
                raw_bytes_for_hash=file_bytes,
                extracted_text=parsed.text,
                filename=parsed.filename,
                metadata={"filename": parsed.filename, "page_count": parsed.page_count},
            )
            seeded += 1

        logger.info("Auto-seeded %d realistic demo events for live showcase.", seeded)
        return seeded
    finally:
        if owns_session:
            db.close()
