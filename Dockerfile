# ==============================================================================
# AutoFlow AI — Production Container Image (Python 3.12 Slim, Non-Root)
# ==============================================================================
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install minimal runtime tools for health checks & psycopg2 support
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies first for optimal Docker layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source and sample artifacts
COPY app ./app
COPY sample_data ./sample_data
COPY scripts ./scripts

# Create non-root service user and writable runtime data directory
RUN useradd --create-home --shell /bin/bash autoflow \
    && mkdir -p /app/data/dlq /app/data/notifications \
    && chown -R autoflow:autoflow /app

USER autoflow

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
