"""Isolated pytest fixtures providing temporary SQLite DB, test Settings, and FastAPI TestClient."""

from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.database import Base, get_db

SAMPLE_DATA_DIR = Path(__file__).resolve().parent.parent / "sample_data"


@pytest.fixture()
def test_settings(tmp_path: Path) -> Settings:
    """Create isolated fast-retry mock Settings pointing to temporary directories."""
    db_file = tmp_path / "test_autoflow.db"
    data_dir = tmp_path / "data"
    settings = Settings(
        environment="test",
        database_url=f"sqlite:///{db_file.as_posix()}",
        ai_provider="mock",
        openai_api_key="",
        anthropic_api_key="",
        retry_max_attempts=3,
        retry_base_delay_seconds=0.01,
        retry_max_delay_seconds=0.05,
        retry_backoff_factor=2.0,
        slack_webhook_url="",
        telegram_bot_token="",
        telegram_chat_id="",
        webhook_api_key="",
        data_dir=str(data_dir),
    )
    settings.ensure_data_dirs()
    return settings


@pytest.fixture()
def client(test_settings: Settings) -> Generator[TestClient, None, None]:
    """Provide a FastAPI TestClient backed by a fresh SQLite database per test."""
    engine = create_engine(
        test_settings.database_url,
        connect_args={"check_same_thread": False},
        future=True,
    )
    TestingSessionLocal = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )

    from app.models import db_models  # noqa: F401

    Base.metadata.create_all(bind=engine)

    app = create_app()

    def _override_get_db() -> Generator[Session, None, None]:
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: test_settings

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()
