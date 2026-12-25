# ClaimConnect Voice Agent — Production Container (Railway / Cloud Run / Docker)
# Purpose: Packages the FastAPI + LangGraph + Twilio Conversation Relay + MMS Vision
#          server with PostgreSQL (psycopg) and persistent /app/data photo storage.

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PHOTO_STORAGE_DIR=/app/data/photos

WORKDIR /app

# Install minimal system libs required by psycopg / TLS certificates
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies first for optimal Docker layer caching
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# Copy application source, evals, and documentation
COPY app ./app
COPY evals ./evals
COPY docs ./docs
COPY LICENSE README.md ./

# Ensure persistent data directory exists (mounted as Railway Volume at /app/data)
RUN mkdir -p /app/data/photos

EXPOSE 8080

# Railway injects $PORT dynamically; default to 8080 locally
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips='*'"]
