# AutoFlow AI — Intelligent Lead & Invoice Automation Engine

[![Live Demo](https://img.shields.io/badge/Live%20Demo-AutoFlow%20Dashboard-6366F1?style=for-the-badge&logo=render&logoColor=white)](https://autoflow-ai-khzc.onrender.com/dashboard)
[![Swagger API](https://img.shields.io/badge/Live%20API-Swagger%20Docs-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://autoflow-ai-khzc.onrender.com/docs)

[![AutoFlow AI CI](https://github.com/dastonbekdeveloper/autoflow-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/dastonbekdeveloper/autoflow-ai/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)
![SQLAlchemy 2.0](https://img.shields.io/badge/SQLAlchemy-2.0-D71F00)
![Docker Ready](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

> **Live Production Demo**: [Open Operations Dashboard](https://autoflow-ai-khzc.onrender.com/dashboard) · [Interactive Swagger API Docs](https://autoflow-ai-khzc.onrender.com/docs) *(hosted on Render Free Tier — first load may take ~25s if sleeping; click **"+ Test Ingestion"** to test live JSON & PDF processing with zero API keys!)*

> **Enterprise-grade AI Webhook, Document Processing, and Business Workflow Automation Engine** built with **Python 3.12, FastAPI, SQLAlchemy 2.0, Pydantic v2, OpenAI/Claude Structured Outputs, PostgreSQL/SQLite, and Docker**.

AutoFlow AI ingests inbound business events—whether raw CRM/n8n/webform JSON webhooks or uploaded PDF/text vendor invoices—extracts strictly validated structured data using LLMs (with a zero-API-key heuristic Mock mode for instant local execution), routes priority alerts to Slack & Telegram, enforces idempotency, recovers from transient failures via exponential backoff, quarantines exhausted payloads in a Dead-Letter Queue (DLQ), and surfaces real-time telemetry and ROI metrics in a single-page Tailwind CSS dashboard.

---

## Key Enterprise Capabilities

- **Unified Dual-Mode Ingestion (`POST /webhook/incoming`)**: Seamlessly accepts both `application/json` lead/support payloads and `multipart/form-data` PDF/text invoice uploads on a single hardened gateway with optional `X-API-Key` authentication.
- **Multi-Provider Structured AI Engine**: Native OpenAI Structured Outputs (`beta.chat.completions.parse`), Anthropic Claude strict tool-use JSON schemas, and an intelligent deterministic **Mock Mode** so anyone can run and test end-to-end with zero API keys.
- **Idempotency Guard**: 4-tier deduplication (`X-Idempotency-Key` header → payload key → `source:external_id` → canonical SHA-256 hash) eliminates duplicate invoice bookings, double-notifications, and wasted LLM spend.
- **Resilient Exponential Backoff & DLQ**: Distinguishes transient API failures (HTTP 429/5xx/timeouts) from permanent validation errors; automatically retries with jittered exponential backoff while recording live `RETRYING` state transitions, and quarantines exhausted payloads in both SQL (`dead_letter_queue`) and an append-only NDJSON log (`data/dlq/dead_letter_queue.jsonl`) with one-click replay.
- **Full Audit Trail & Outbound Alerting**: Every stage (`INGESTION`, `IDEMPOTENCY`, `DOCUMENT_PARSE`, `RETRY`, `AI_EXTRACTION`, `NOTIFICATION`, `DLQ`, `REPROCESS`) is persisted to `audit_logs`. Sends formatted **Slack Block Kit** and **Telegram HTML** webhooks—or runs a full local **Webhook Simulator** viewable right in `/dashboard`.
- **Live Executive Dashboard (`/dashboard`)**: Zero-build single-page Tailwind CSS operations console with live KPIs, category distribution, event inspector (with copyable AI replies and audit timeline), interactive JSON/PDF test uploader, DLQ replay controls, and live ROI tracking.

---

## System Architecture

```mermaid
flowchart LR
    subgraph Sources["Inbound Channels"]
        A1["CRM / Webform / n8n\n(application/json)"]
        A2["AP Portal / Email Parser\n(multipart PDF / TXT)"]
    end

    subgraph Gateway["FastAPI Ingestion & Orchestration"]
        B1["POST /webhook/incoming\nAuth + Content Router"]
        B2["Idempotency Guard\nHeader / External ID / SHA-256"]
        B3["Document Parser\npypdf / UTF-8 Normalizer"]
        B4["Exponential Backoff\nRetry Engine + Jitter"]
    end

    subgraph AI["Structured AI Extraction Layer"]
        C1["OpenAI Structured Output"]
        C2["Anthropic Claude Tool Schema"]
        C3["Zero-Key Heuristic Mock Engine"]
    end

    subgraph Storage["Persistence & Reliability"]
        D1[("PostgreSQL / SQLite\nevents · audit_logs · notifications")]
        D2[("Dead-Letter Queue\nSQL Table + NDJSON File")]
    end

    subgraph Outputs["Downstream Ops & Observability"]
        E1["Slack Block Kit & Telegram\n(Live or Local Simulator)"]
        E2["Live Tailwind Dashboard\nGET /dashboard & /api/metrics"]
    end

    A1 --> B1
    A2 --> B1
    B1 --> B2
    B2 -- "Duplicate (200 OK)" --> D1
    B2 -- "New Event (PENDING)" --> B3
    B3 --> B4
    B4 --> C1
    B4 --> C2
    B4 --> C3
    C1 & C2 & C3 -- "Validated Pydantic v2 JSON" --> D1
    D1 --> E1
    D1 --> E2
    B4 -- "Retries Exhausted (FAILED)" --> D2
    D2 -- "Ops Alert" --> E1
    D2 -- "Manual Replay" --> B4
```

### Event Processing Lifecycle

```mermaid
sequenceDiagram
    participant Client as Webhook / n8n / Portal
    participant API as AutoFlow FastAPI
    participant DB as SQLAlchemy DB
    participant AI as LLM / Mock Extractor
    participant Notify as Slack & Telegram
    participant DLQ as Dead-Letter Queue

    Client->>API: POST /webhook/incoming (JSON or PDF)
    API->>DB: Check Idempotency Key
    alt Duplicate Already Processed
        DB-->>API: Cached SUCCESS Event
        API-->>Client: 200 OK (duplicate=true)
    else New Payload
        API->>DB: Insert Event (status=PENDING) + AuditLog
        loop Exponential Backoff (up to RETRY_MAX_ATTEMPTS)
            API->>AI: Structured Extract + Classify + Draft Reply
            alt Transient 429 / 5xx / Timeout
                API->>DB: Update status=RETRYING + AuditLog
            else Success
                AI-->>API: Validated ExtractedData (Pydantic v2)
                API->>DB: Update status=SUCCESS + Extracted JSON
                API->>Notify: Dispatch Slack Block Kit + Telegram HTML
                API-->>Client: 201 Created
            end
        end
        opt All Retries Exhausted
            API->>DB: Update status=FAILED
            API->>DLQ: Persist SQL Record + Append NDJSON File
            API->>Notify: Send High-Priority DLQ Ops Alert
            API-->>Client: 202 Accepted (X-AutoFlow-DLQ-Id)
        end
    end
```

---

## Project Structure

```text
autoflow-ai/
├── app/
│   ├── api/
│   │   └── routes.py            # Dual-mode /webhook/incoming, /api/*, /health, /dashboard
│   ├── core/
│   │   ├── config.py            # Pydantic Settings v2 configuration
│   │   ├── exceptions.py        # Transient vs. Permanent domain exceptions
│   │   ├── logging.py           # Structured JSON/console observability logging
│   │   └── retry.py             # Exponential backoff + jitter retry engine
│   ├── models/
│   │   ├── database.py          # SQLAlchemy 2.0 engine (SQLite WAL & PostgreSQL pool)
│   │   └── db_models.py         # AutomationEvent, AuditLog, DeadLetterRecord, NotificationLog
│   ├── schemas/
│   │   └── schemas.py           # Pydantic v2 contracts & structured LLM ExtractedData
│   ├── services/
│   │   ├── ai_extractor.py      # OpenAI, Anthropic Claude, and Smart Mock provider
│   │   ├── dlq.py               # Dead-Letter Queue SQL + NDJSON mirror service
│   │   ├── document_parser.py   # pypdf PDF & text extraction with size/type validation
│   │   ├── idempotency.py       # Multi-layer idempotency key & SHA-256 deduplication
│   │   ├── notifier.py          # Slack Block Kit + Telegram dispatcher & local simulator
│   │   └── pipeline.py          # End-to-end stateful automation orchestrator
│   ├── templates/
│   │   └── dashboard.html       # Live Tailwind CSS operations & testing dashboard
│   └── main.py                  # FastAPI app factory & lifespan bootstrap
├── sample_data/                 # Realistic JSON leads, outage ticket, TXT & PDF invoices
├── scripts/
│   ├── generate_sample_pdfs.py  # Reproducible valid sample PDF invoice generator
│   └── run_demo.py              # One-command full capability demo runner
├── tests/                       # Comprehensive pytest unit & integration test suite
├── Dockerfile                   # Slim non-root Python 3.12 production container
├── docker-compose.yml           # PostgreSQL 16 + AutoFlow AI full stack
├── requirements.txt
└── .env.example
```

---

## Quick Start

### Option 1: Run Locally with Python (Zero API Keys Needed)

```bash
cd autoflow-ai

# 1. Create and activate virtual environment
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Copy environment template (runs in intelligent Mock Mode out-of-the-box)
cp .env.example .env

# 4. Launch FastAPI server
uvicorn app.main:app --reload --port 8000
```

Open:
- **Live Operations Dashboard**: http://127.0.0.1:8000/dashboard
- **Interactive Swagger / OpenAPI Docs**: http://127.0.0.1:8000/docs

### Option 2: Run Full Stack with Docker Compose (PostgreSQL + API)

```bash
cd autoflow-ai
cp .env.example .env
docker compose up --build -d
```

### Option 3: One-Click Cloud Deploy (Render.com Free Tier / Railway)

This repository ships with a ready-to-use `render.yaml` Blueprint and dynamic `$PORT` Docker configuration:

1. Sign in to [Render.com](https://render.com) with GitHub.
2. Click **New + → Blueprint** and select `dastonbekdeveloper/autoflow-ai`.
3. Click **Apply** — Render automatically builds the Docker image, enables `AUTO_SEED_DEMO_DATA=true` so the live dashboard is pre-populated with realistic leads, PDF invoices, and DLQ examples on every boot, and exposes your public HTTPS `/dashboard` URL at `$0/month` (zero OpenAI spend in `mock` mode).

To enable live LLM extraction or live notifications, set any of the following in `.env`:
- `OPENAI_API_KEY=sk-...` (auto-switches from `mock` to `openai`)
- `ANTHROPIC_API_KEY=sk-ant-...` (auto-switches to `anthropic`)
- `SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...`
- `TELEGRAM_BOT_TOKEN=...` and `TELEGRAM_CHAT_ID=...`

---

## API Documentation & `curl` Examples

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `POST` | `/webhook/incoming` | Ingest raw JSON payload **or** multipart PDF/text document |
| `GET` | `/dashboard` | Live Tailwind CSS operations & ROI dashboard |
| `GET` | `/health` | Liveness/readiness check (DB, AI provider, notification mode, uptime) |
| `GET` | `/api/metrics` | Live KPIs, category breakdown, ROI metrics, and recent events |
| `GET` | `/api/events` | Filterable list of all processed events (`?status=SUCCESS&category=SALES_LEAD`) |
| `GET` | `/api/events/{event_id}` | Full event detail with extracted fields, drafted reply, audit trail, notifications |
| `POST` | `/api/events/{event_id}/reprocess` | Replay any event cleanly through the pipeline |
| `GET` | `/api/dlq` | Inspect Dead-Letter Queue records awaiting manual review |
| `POST` | `/api/dlq/{dlq_id}/resolve` | Resolve a DLQ item (optionally triggering immediate replay) |
| `GET` | `/api/notifications` | View live/simulated Slack & Telegram notification payloads |

### 1. Ingest a Raw Lead Inquiry (JSON)

```bash
curl -X POST http://127.0.0.1:8000/webhook/incoming \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: crm-lead-9012" \
  -d @sample_data/lead_enterprise_saas.json
```

### 2. Upload a Vendor Invoice PDF (`multipart/form-data`)

```bash
curl -X POST http://127.0.0.1:8000/webhook/incoming \
  -F "file=@sample_data/invoice_cloud_infrastructure.pdf;type=application/pdf" \
  -F "source=ap_invoice_portal"
```

### 3. Verify Idempotency Deduplication

Run the exact same command from Step 1 or Step 2 again—AutoFlow returns `HTTP 200 OK` with `"duplicate": true` and `X-Idempotency-Replayed: true` without duplicating database records, LLM calls, or Slack alerts.

### 4. Demonstrate Exponential Backoff Recovery & Dead-Letter Queue

```bash
# Fails 2 attempts transiently with exponential backoff, succeeds on attempt 3
curl -X POST http://127.0.0.1:8000/webhook/incoming \
  -H "Content-Type: application/json" \
  -d @sample_data/retry_recovery_demo.json

# Exhausts all retries -> quarantined in SQL DLQ table + data/dlq/dead_letter_queue.jsonl
curl -X POST http://127.0.0.1:8000/webhook/incoming \
  -H "Content-Type: application/json" \
  -d @sample_data/failed_dlq_demo.json

# Inspect Dead-Letter Queue
curl http://127.0.0.1:8000/api/dlq
```

### 5. Run the Automated Demo & Unit Test Suite

```bash
# Populate dashboard with all realistic leads, PDFs, retries, and DLQ samples
python scripts/run_demo.py

# Run pytest suite
pytest -v
```

---

## Business Value & ROI

Manual lead triage, vendor invoice data entry, and response drafting are among the highest-friction bottlenecks for growing B2B agencies, logistics firms, SaaS teams, and finance departments.

### Manual Process vs. AutoFlow AI

| Operational Metric | Traditional Manual Workflow | With AutoFlow AI | Impact |
| :--- | :--- | :--- | :--- |
| **Avg. Handling Time / Item** | 12–15 minutes (read, key into ERP/CRM, classify, reply, notify team) | **< 2 seconds** automated end-to-end | **99% latency reduction** |
| **Inbound Lead Response SLA** | 4–24 business hours | **Instant draft + real-time Slack/Telegram alert** | **Higher lead-to-call conversion** |
| **Duplicate Invoice Risk** | Frequent double-entry across email & AP portals | **Zero** (SHA-256 + idempotency key enforcement) | **Prevents costly duplicate payouts** |
| **Silent Integration Failures** | Lost webhooks / unmonitored scripts | **Exponential backoff + DLQ + instant Ops alert** | **Zero silent data loss** |
| **Compliance & Auditability** | Scattered email threads | **Immutable SQL audit trail per event** | **Audit-ready operations** |

### Conservative Monthly ROI Model (Mid-Market Client: 1,000 Events/Month)

Assuming a typical client receiving **600 vendor invoices** and **400 inbound sales/support requests** per month (12 manual minutes saved per item at a blended operations labor cost of **$45/hour**):

- **Manual Hours Eliminated**: `1,000 events × 12 min / 60 = 200 hours / month` (~1.25 FTE capacity reclaimed)
- **Direct Labor Cost Saved**: `200 hours × $45/hr = $9,000 / month` (**$108,000 / year**)
- **Estimated Infrastructure + LLM Operating Cost**: `~$35–$85 / month` (using `gpt-4o-mini` + small container host)
- **Net First-Year ROI**: **> 100x operating cost**—typically paying back custom implementation cost within the **first 3–4 weeks** of deployment.

---

## Production Hardening Roadmap (Client Handover Notes)

When deploying AutoFlow AI into a client's production AWS/GCP/Render/Railway environment:
1. Enable `WEBHOOK_API_KEY` (or HMAC webhook signature verification per upstream provider such as Stripe/HubSpot).
2. Point `DATABASE_URL` to managed PostgreSQL (RDS / Supabase / Cloud SQL) and add Alembic migrations for future schema evolution.
3. For high-throughput bursts (>100 req/sec), decouple `/webhook/incoming` from LLM execution using Redis + Celery/ARQ workers while keeping the exact same `AutomationPipeline` service intact.
4. Connect `n8n` or Make.com downstream to consume `/api/events` or trigger CRM/ERP upserts (HubSpot, Salesforce, Xero, QuickBooks, NetSuite).
