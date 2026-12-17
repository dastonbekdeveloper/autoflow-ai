"""Idempotency key resolution and duplicate-submission protection."""

import hashlib
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import AutomationEvent

_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9._:-]+")


def compute_payload_hash(raw_bytes: bytes) -> str:
    """Compute a deterministic SHA-256 fingerprint for raw JSON text or binary document bytes."""
    return hashlib.sha256(raw_bytes).hexdigest()


def resolve_idempotency_key(
    *,
    header_key: str | None,
    payload_key: str | None,
    external_id: str | None,
    source: str,
    payload_hash: str,
) -> str:
    """Resolve the canonical idempotency key with strict precedence.

    Precedence:
      1. Explicit `X-Idempotency-Key` HTTP header
      2. Explicit `idempotency_key` field in payload / form data
      3. `source:external_id` composite identifier
      4. Deterministic `sha256:<digest>` fingerprint of normalized content
    """
    for candidate in (header_key, payload_key):
        if candidate and candidate.strip():
            sanitized = _SAFE_KEY_RE.sub("-", candidate.strip())[:128]
            if sanitized:
                return sanitized

    if external_id and external_id.strip():
        clean_source = _SAFE_KEY_RE.sub("-", source.strip().lower())[:32]
        clean_ext = _SAFE_KEY_RE.sub("-", external_id.strip())[:90]
        return f"{clean_source}:{clean_ext}"

    return f"sha256:{payload_hash[:48]}"


def find_existing_event(db: Session, idempotency_key: str) -> AutomationEvent | None:
    """Lookup an existing AutomationEvent by its canonical idempotency key."""
    stmt = select(AutomationEvent).where(AutomationEvent.idempotency_key == idempotency_key)
    return db.execute(stmt).scalar_one_or_none()
