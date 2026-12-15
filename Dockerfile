# Production Dockerfile for Railway and Docker Compose (single long-polling worker)
# - Pinned slim Python 3.12 runtime (minimal image size, low RAM/CPU)
# - No web server or exposed port required (outbound HTTPS polling only)
# - Handles Railway root-owned /data volume mount permissions, then drops to non-root UID 10001
# - Runs Python directly as PID 1 via exec for clean SIGTERM graceful shutdown + SQLite WAL checkpoint
FROM python:3.12.10-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2 \
    DATABASE_PATH=/data/assistant.sqlite3 \
    BACKUP_DIR=/data/backups \
    BACKUP_INTERVAL_HOURS=24 \
    BACKUP_RETENTION_COUNT=7

WORKDIR /app

RUN groupadd --gid 10001 botuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin botuser \
    && mkdir -p /data /data/backups \
    && chown -R botuser:botuser /app /data

# Install pinned runtime-only dependencies first for optimal Docker layer caching
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

# Copy application source (including SQLite migrations) and normalize entrypoint line endings
COPY pyproject.toml ./
COPY company_assistant ./company_assistant
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh \
    && chmod 755 /usr/local/bin/entrypoint.sh \
    && chown -R botuser:botuser /app

VOLUME ["/data"]
STOPSIGNAL SIGTERM

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "-m", "company_assistant"]
