"""Tests covering dual-mode JSON + PDF/TXT ingestion, AI extraction, validation, and API key auth."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from tests.conftest import SAMPLE_DATA_DIR


def test_ingest_enterprise_sales_lead_json(client: TestClient) -> None:
    payload = json.loads((SAMPLE_DATA_DIR / "lead_enterprise_saas.json").read_text(encoding="utf-8"))
    resp = client.post("/webhook/incoming", json=payload)

    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "SUCCESS"
    assert body["duplicate"] is False
    assert body["category"] == "SALES_LEAD"
    assert body["ai_provider"] == "mock"
    assert body["notifications_dispatched"] == 2

    extracted = body["extracted_data"]
    assert extracted["name"] == "Elena Vance"
    assert extracted["company"] == "Vanguard Logistics Inc."
    assert extracted["email"] == "elena.vance@vanguardlogistics.io"
    assert extracted["budget_or_amount"] == 34500.0
    assert extracted["currency"] == "USD"
    assert extracted["due_date"] == "2027-01-25"
    assert extracted["urgency_score"] >= 8
    assert "Elena" in body["drafted_reply"]

    # Verify full detail & audit logs persisted
    detail = client.get(f"/api/events/{body['event_id']}").json()
    stages = [log["stage"] for log in detail["audit_logs"]]
    assert "INGESTION" in stages
    assert "AI_EXTRACTION" in stages
    assert "NOTIFICATION" in stages
    assert len(detail["notifications"]) == 2


def test_ingest_critical_support_ticket_json(client: TestClient) -> None:
    payload = json.loads(
        (SAMPLE_DATA_DIR / "support_ticket_outage.json").read_text(encoding="utf-8")
    )
    resp = client.post("/webhook/incoming", json=payload)

    assert resp.status_code == 201
    body = resp.json()
    assert body["category"] == "SUPPORT_TICKET"
    assert body["extracted_data"]["urgency_score"] >= 9
    assert body["extracted_data"]["company"] == "FinScale Technologies"
    assert "Priority-1" in body["drafted_reply"]


def test_upload_real_pdf_invoice(client: TestClient) -> None:
    pdf_path = SAMPLE_DATA_DIR / "invoice_cloud_infrastructure.pdf"
    assert pdf_path.exists(), "Sample PDF invoice must exist"

    with pdf_path.open("rb") as fh:
        resp = client.post(
            "/webhook/incoming",
            files={"file": (pdf_path.name, fh, "application/pdf")},
            data={"source": "ap_invoice_portal"},
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "SUCCESS"
    assert body["category"] == "INVOICE_PROCESSING"

    extracted = body["extracted_data"]
    assert extracted["invoice_number"] == "INV-2026-5504"
    assert extracted["budget_or_amount"] == 14450.0
    assert extracted["currency"] == "USD"
    assert extracted["due_date"] == "2026-12-22"
    assert extracted["email"] == "hannah.brooks@stratoscloud.io"
    assert "INV-2026-5504" in body["drafted_reply"]


def test_upload_overdue_pdf_invoice_scores_critical_urgency(client: TestClient) -> None:
    pdf_path = SAMPLE_DATA_DIR / "invoice_overdue_legal.pdf"
    with pdf_path.open("rb") as fh:
        resp = client.post(
            "/webhook/incoming",
            files={"file": (pdf_path.name, fh, "application/pdf")},
            data={"source": "legal_billing"},
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["category"] == "INVOICE_PROCESSING"
    assert body["extracted_data"]["invoice_number"] == "INV-2026-3109"
    assert body["extracted_data"]["budget_or_amount"] == 6850.0
    assert body["extracted_data"]["urgency_score"] >= 9


def test_upload_plain_text_invoice(client: TestClient) -> None:
    txt_path = SAMPLE_DATA_DIR / "invoice_consulting_services.txt"
    with txt_path.open("rb") as fh:
        resp = client.post(
            "/webhook/incoming",
            files={"file": (txt_path.name, fh, "text/plain")},
            data={"source": "email_attachment"},
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["category"] == "INVOICE_PROCESSING"
    assert body["extracted_data"]["invoice_number"] == "INV-2026-8841"
    assert body["extracted_data"]["budget_or_amount"] == 9170.0
    assert body["extracted_data"]["due_date"] == "2027-01-09"


def test_validation_and_error_responses(client: TestClient) -> None:
    # Empty JSON body -> 422
    r_empty = client.post(
        "/webhook/incoming",
        content=b"",
        headers={"Content-Type": "application/json"},
    )
    assert r_empty.status_code == 422

    # Unsupported media type -> 415
    r_xml = client.post(
        "/webhook/incoming",
        content=b"<lead>hello</lead>",
        headers={"Content-Type": "application/xml"},
    )
    assert r_xml.status_code == 415

    # Unsupported file extension -> 400
    r_bad_ext = client.post(
        "/webhook/incoming",
        files={"file": ("malware.exe", b"MZ\x90\x00", "application/octet-stream")},
    )
    assert r_bad_ext.status_code == 400

    # Corrupted PDF -> 400
    r_bad_pdf = client.post(
        "/webhook/incoming",
        files={"file": ("broken.pdf", b"%PDF-1.4 corrupted garbage bytes", "application/pdf")},
    )
    assert r_bad_pdf.status_code == 400


def test_optional_webhook_api_key_enforcement(client: TestClient, test_settings: Settings) -> None:
    secured_settings = test_settings.model_copy(update={"webhook_api_key": "super-secret-key"})
    client.app.dependency_overrides[get_settings] = lambda: secured_settings  # type: ignore[attr-defined]

    payload = {"source": "api", "message": "Requesting a quote for workflow automation ($10,000)."}

    unauthorized = client.post("/webhook/incoming", json=payload)
    assert unauthorized.status_code == 401

    authorized = client.post(
        "/webhook/incoming",
        json=payload,
        headers={"X-API-Key": "super-secret-key"},
    )
    assert authorized.status_code == 201
