"""Tests verifying idempotency deduplication, exponential backoff retries, DLQ capture, and replay."""

import json

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.retry import RetryPolicy
from tests.conftest import SAMPLE_DATA_DIR


def test_idempotency_via_explicit_header_key(client: TestClient) -> None:
    payload = {
        "source": "hubspot",
        "sender_name": "Jordan Lee",
        "sender_email": "jordan@acme.io",
        "message": "Interested in an automation proposal with $20,000 budget.",
    }
    first = client.post(
        "/webhook/incoming",
        json=payload,
        headers={"X-Idempotency-Key": "idem-header-001"},
    )
    second = client.post(
        "/webhook/incoming",
        json=payload,
        headers={"X-Idempotency-Key": "idem-header-001"},
    )

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers.get("X-Idempotency-Replayed") == "true"
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]

    # Confirm only 1 event exists in DB and IDEMPOTENCY audit entry was logged
    events = client.get("/api/events").json()
    assert len(events) == 1
    detail = client.get(f"/api/events/{first.json()['event_id']}").json()
    assert any(log["stage"] == "IDEMPOTENCY" for log in detail["audit_logs"])


def test_idempotency_via_canonical_sha256_hash(client: TestClient) -> None:
    # Different JSON key order with identical semantic content should hash identically
    raw_a = '{"source":"web","message":"Looking for CRM automation quote $12,000"}'
    raw_b = '{"message":"Looking for CRM automation quote $12,000","source":"web"}'

    r1 = client.post("/webhook/incoming", content=raw_a, headers={"Content-Type": "application/json"})
    r2 = client.post("/webhook/incoming", content=raw_b, headers={"Content-Type": "application/json"})

    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r2.json()["duplicate"] is True
    assert r2.json()["event_id"] == r1.json()["event_id"]


def test_idempotency_for_duplicate_pdf_upload(client: TestClient) -> None:
    pdf_bytes = (SAMPLE_DATA_DIR / "invoice_cloud_infrastructure.pdf").read_bytes()

    r1 = client.post(
        "/webhook/incoming",
        files={"file": ("invoice_cloud_infrastructure.pdf", pdf_bytes, "application/pdf")},
    )
    r2 = client.post(
        "/webhook/incoming",
        files={"file": ("invoice_cloud_infrastructure.pdf", pdf_bytes, "application/pdf")},
    )

    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r2.json()["duplicate"] is True
    assert r2.json()["event_id"] == r1.json()["event_id"]


def test_exponential_backoff_recovery_after_transient_failures(client: TestClient) -> None:
    payload = json.loads((SAMPLE_DATA_DIR / "retry_recovery_demo.json").read_text(encoding="utf-8"))
    resp = client.post("/webhook/incoming", json=payload)

    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "SUCCESS"
    assert body["retry_count"] == 2
    assert body["category"] == "SALES_LEAD"
    assert body["extracted_data"]["budget_or_amount"] == 16500.0

    # Verify RETRY audit trail captured both backoff attempts
    detail = client.get(f"/api/events/{body['event_id']}").json()
    retry_logs = [log for log in detail["audit_logs"] if log["stage"] == "RETRY"]
    assert len(retry_logs) == 2


def test_retry_exhaustion_captures_dlq_and_supports_replay(
    client: TestClient, test_settings: Settings
) -> None:
    payload = json.loads((SAMPLE_DATA_DIR / "failed_dlq_demo.json").read_text(encoding="utf-8"))
    resp = client.post("/webhook/incoming", json=payload)

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "FAILED"
    assert body["retry_count"] == 2  # 3 total attempts = 2 retries
    assert body["dlq_id"] is not None
    assert resp.headers.get("X-AutoFlow-DLQ-Id") == body["dlq_id"]

    # Verify Dead-Letter Queue SQL table
    dlq_list = client.get("/api/dlq").json()
    assert len(dlq_list) == 1
    assert dlq_list[0]["id"] == body["dlq_id"]
    assert dlq_list[0]["attempts"] == 3
    assert dlq_list[0]["resolved"] is False

    # Verify append-only NDJSON DLQ mirror file was written
    dlq_file = test_settings.dlq_file_path
    assert dlq_file.exists()
    lines = [json.loads(line) for line in dlq_file.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 1
    assert lines[0]["dlq_id"] == body["dlq_id"]

    # Replay the quarantined DLQ record -> transitions to SUCCESS & resolves DLQ
    resolve_resp = client.post(
        f"/api/dlq/{body['dlq_id']}/resolve",
        json={"resolution_notes": "Upstream LLM recovered; replayed.", "reprocess": True},
    )
    assert resolve_resp.status_code == 200
    assert resolve_resp.json()["resolved"] is True

    replayed_event = client.get(f"/api/events/{body['event_id']}").json()
    assert replayed_event["status"] == "SUCCESS"
    assert replayed_event["error_message"] is None
    assert client.get("/api/dlq").json() == []


def test_retry_policy_exponential_backoff_bounds() -> None:
    policy = RetryPolicy(
        max_attempts=5,
        base_delay_seconds=1.0,
        max_delay_seconds=5.0,
        backoff_factor=2.0,
        jitter_ratio=0.0,
    )
    assert policy.compute_delay(1) == 1.0
    assert policy.compute_delay(2) == 2.0
    assert policy.compute_delay(3) == 4.0
    assert policy.compute_delay(4) == 5.0  # Capped at max_delay_seconds
