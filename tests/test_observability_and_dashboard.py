"""Tests for health endpoint, live metrics/ROI calculations, notifications API, and Tailwind dashboard."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.models.database import Base
from app.services.seeder import seed_demo_data_if_empty
from tests.conftest import SAMPLE_DATA_DIR


def test_health_endpoint(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert data["database_connected"] is True
    assert data["ai_provider"] == "mock"
    assert data["notification_mode"] == "simulator"


def test_metrics_notifications_and_dashboard_rendering(client: TestClient) -> None:
    # Seed 1 sales lead, 1 PDF invoice, and 1 failed DLQ event
    lead = json.loads((SAMPLE_DATA_DIR / "lead_enterprise_saas.json").read_text(encoding="utf-8"))
    client.post("/webhook/incoming", json=lead)

    pdf_path = SAMPLE_DATA_DIR / "invoice_cloud_infrastructure.pdf"
    with pdf_path.open("rb") as fh:
        client.post(
            "/webhook/incoming",
            files={"file": (pdf_path.name, fh, "application/pdf")},
        )

    failed = json.loads((SAMPLE_DATA_DIR / "failed_dlq_demo.json").read_text(encoding="utf-8"))
    client.post("/webhook/incoming", json=failed)

    # Check live metrics
    metrics_resp = client.get("/api/metrics")
    assert metrics_resp.status_code == 200
    m = metrics_resp.json()
    assert m["total_events"] == 3
    assert m["successful_events"] == 2
    assert m["failed_events"] == 1
    assert m["open_dlq_count"] == 1
    assert m["category_breakdown"]["SALES_LEAD"] == 1
    assert m["category_breakdown"]["INVOICE_PROCESSING"] == 1
    assert m["total_tracked_value_usd"] == 34500.0 + 14450.0
    assert m["roi"]["total_hours_saved"] == 0.4  # 2 * 12 min / 60
    assert m["roi"]["estimated_cost_savings_usd"] == 18.0

    # Check simulated Slack & Telegram notification stream
    slack_notifs = client.get("/api/notifications?channel=slack").json()
    telegram_notifs = client.get("/api/notifications?channel=telegram").json()
    assert len(slack_notifs) == 3  # 2 success alerts + 1 DLQ alert
    assert len(telegram_notifs) == 3
    assert "blocks" in slack_notifs[0]["payload"]
    assert telegram_notifs[0]["payload"]["parse_mode"] == "HTML"

    # Check dashboard HTML page & root redirect
    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert "AutoFlow AI" in dash.text
    assert "Operations Dashboard" in dash.text
    assert "Dead-Letter Queue" in dash.text

    root = client.get("/", follow_redirects=False)
    assert root.status_code == 302
    assert root.headers["location"] == "/dashboard"


@pytest.mark.asyncio
async def test_startup_demo_seeder_is_idempotent(test_settings: Settings) -> None:
    engine = create_engine(
        test_settings.database_url,
        connect_args={"check_same_thread": False},
        future=True,
    )
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    from app.models import db_models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    db = TestingSession()
    try:
        first_count = await seed_demo_data_if_empty(test_settings, db_override=db)
        assert first_count == 8

        # Second call must detect existing records and skip re-seeding
        second_count = await seed_demo_data_if_empty(test_settings, db_override=db)
        assert second_count == 0
    finally:
        db.close()
        engine.dispose()

