"""End-to-end interactive demo runner exercising every AutoFlow AI enterprise capability.

Usage:
    1. Start server: uvicorn app.main:app --reload
    2. Run demo:     python scripts/run_demo.py
"""

import json
import sys
from pathlib import Path

import httpx

BASE_URL = "http://127.0.0.1:8000"
SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"


def print_banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


def main() -> None:
    with httpx.Client(base_url=BASE_URL, timeout=30.0) as client:
        # 1. Health Check
        print_banner("1. System Health Check")
        try:
            health = client.get("/health").json()
        except httpx.ConnectError:
            print(f"ERROR: Could not connect to {BASE_URL}. Start the server first:")
            print("       uvicorn app.main:app --reload")
            sys.exit(1)
        print(json.dumps(health, indent=2))

        # 2. JSON Webhooks (Sales Leads + Production Support Ticket)
        print_banner("2. Ingesting Raw JSON Lead & Support Webhooks")
        for filename in (
            "lead_enterprise_saas.json",
            "lead_crm_retainer.json",
            "support_ticket_outage.json",
        ):
            payload = json.loads((SAMPLE_DIR / filename).read_text(encoding="utf-8"))
            resp = client.post("/webhook/incoming", json=payload)
            body = resp.json()
            print(
                f"[{resp.status_code}] {filename} -> status={body['status']} "
                f"category={body['category']} urgency={body['extracted_data']['urgency_score']}/10 "
                f"duplicate={body['duplicate']}"
            )

        # 3. Idempotency Guard Demonstration
        print_banner("3. Idempotency Duplicate Protection Check")
        dup_payload = json.loads((SAMPLE_DIR / "lead_enterprise_saas.json").read_text(encoding="utf-8"))
        dup_resp = client.post("/webhook/incoming", json=dup_payload)
        dup_body = dup_resp.json()
        print(
            f"[{dup_resp.status_code}] Re-sent lead_enterprise_saas.json -> "
            f"duplicate={dup_body['duplicate']} (X-Idempotency-Replayed={dup_resp.headers.get('x-idempotency-replayed')}) "
            f"event_id={dup_body['event_id']}"
        )

        # 4. Uploaded PDF & Text Invoices
        print_banner("4. Uploading Real PDF & Plain-Text Invoices (Multipart)")
        for filename, mime in (
            ("invoice_cloud_infrastructure.pdf", "application/pdf"),
            ("invoice_overdue_legal.pdf", "application/pdf"),
            ("invoice_consulting_services.txt", "text/plain"),
        ):
            file_path = SAMPLE_DIR / filename
            with file_path.open("rb") as fh:
                resp = client.post(
                    "/webhook/incoming",
                    files={"file": (filename, fh, mime)},
                    data={"source": "ap_invoice_portal"},
                )
            body = resp.json()
            ext = body.get("extracted_data") or {}
            print(
                f"[{resp.status_code}] {filename} -> category={body['category']} "
                f"invoice={ext.get('invoice_number')} amount={ext.get('currency')} {ext.get('budget_or_amount')} "
                f"due={ext.get('due_date')} urgency={ext.get('urgency_score')}/10"
            )

        # 5. Exponential Backoff Retry Recovery Demo
        print_banner("5. Exponential Backoff Retry Recovery Demo (2 Transient Failures -> Success)")
        retry_payload = json.loads((SAMPLE_DIR / "retry_recovery_demo.json").read_text(encoding="utf-8"))
        retry_resp = client.post("/webhook/incoming", json=retry_payload)
        retry_body = retry_resp.json()
        print(
            f"[{retry_resp.status_code}] status={retry_body['status']} "
            f"retries_recovered={retry_body['retry_count']} latency={retry_body['processing_time_ms']}ms"
        )

        # 6. Dead-Letter Queue Capture Demo
        print_banner("6. Fault Tolerance: Exhausted Retries -> Dead-Letter Queue (DLQ)")
        dlq_payload = json.loads((SAMPLE_DIR / "failed_dlq_demo.json").read_text(encoding="utf-8"))
        dlq_resp = client.post("/webhook/incoming", json=dlq_payload)
        dlq_body = dlq_resp.json()
        print(
            f"[{dlq_resp.status_code}] status={dlq_body['status']} "
            f"retries={dlq_body['retry_count']} dlq_id={dlq_body['dlq_id']}"
        )

        # 7. Executive Metrics Summary
        print_banner("7. Live Metrics & ROI Summary")
        metrics = client.get("/api/metrics").json()
        print(f"  Total Events Processed : {metrics['total_events']}")
        print(f"  Success Rate           : {metrics['success_rate_pct']}%")
        print(f"  Tracked Pipeline Value : ${metrics['total_tracked_value_usd']:,.2f}")
        print(f"  Open DLQ Records       : {metrics['open_dlq_count']}")
        print(f"  Notifications Sent     : {metrics['total_notifications_sent']}")
        print(
            f"  Estimated ROI Saved    : {metrics['roi']['total_hours_saved']} hrs "
            f"(${metrics['roi']['estimated_cost_savings_usd']:,.2f})"
        )
        print(f"\nOpen the live dashboard in your browser: {BASE_URL}/dashboard")
        print(f"Interactive OpenAPI / Swagger Docs     : {BASE_URL}/docs\n")


if __name__ == "__main__":
    main()
