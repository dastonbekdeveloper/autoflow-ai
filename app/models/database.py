"""Database engine, session factory, and FastAPI dependency supporting SQLite & PostgreSQL."""

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings


class Base(DeclarativeBase):
    """Declarative base class for all AutoFlow AI ORM models."""


def _build_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy engine tuned for either SQLite (local/dev) or PostgreSQL (prod)."""
    if database_url.startswith("sqlite"):
        # Ensure parent directory exists for file-backed SQLite databases
        if ":///" in database_url and ":memory:" not in database_url:
            db_path_str = database_url.split(":///", 1)[1]
            Path(db_path_str).parent.mkdir(parents=True, exist_ok=True)

        engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False},
            future=True,
        )

        # Enable foreign key constraints and WAL mode for resilient local concurrency
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            if ":memory:" not in database_url:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        return engine

    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        pool_recycle=1800,
        future=True,
    )


_settings = get_settings()
engine = _build_engine(_settings.database_url)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)


def init_db(target_engine: Engine | None = None) -> None:
    """Create all database tables if they do not already exist."""
    # Import models so metadata is registered before create_all
    from app.models import db_models  # noqa: F401

    Base.metadata.create_all(bind=target_engine or engine)


def check_db_health(db: Session) -> bool:
    """Run a lightweight connectivity check against the active database."""
    try:
        db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency providing a scoped SQLAlchemy session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
