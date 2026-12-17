"""FastAPI application factory and lifespan initialization for AutoFlow AI."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.models.database import init_db
from app.services.seeder import seed_demo_data_if_empty

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize logging, storage directories, database tables, and optional demo seed."""
    settings = get_settings()
    configure_logging(
        log_level=settings.log_level,
        json_mode=(settings.environment == "production"),
    )
    settings.ensure_data_dirs()
    init_db()
    if settings.auto_seed_demo_data:
        await seed_demo_data_if_empty(settings)
    logger.info(
        "%s v%s started | env=%s | ai_provider=%s | db=%s | auto_seed=%s",
        settings.app_name,
        settings.app_version,
        settings.environment,
        settings.resolved_ai_provider,
        "sqlite" if settings.database_url.startswith("sqlite") else "postgresql",
        settings.auto_seed_demo_data,
    )
    yield
    logger.info("%s shutting down gracefully.", settings.app_name)


def create_app() -> FastAPI:
    """Construct and configure the AutoFlow AI FastAPI application."""
    settings = get_settings()
    application = FastAPI(
        title=f"{settings.app_name} — Intelligent Lead & Invoice Automation Engine",
        description=(
            "Enterprise-grade AI webhook & document automation engine featuring dual-mode JSON/PDF ingestion, "
            "structured LLM extraction (OpenAI/Claude + zero-key Mock mode), idempotency protection, "
            "exponential backoff retries, Dead-Letter Queue quarantine, Slack/Telegram notifications, "
            "and real-time operations telemetry."
        ),
        version=settings.app_version,
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.include_router(router)
    return application


app = create_app()
