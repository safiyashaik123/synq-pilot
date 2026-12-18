# Production image for the Synq procurement pilot.
#
# Secrets are NEVER baked in: DATABASE_URL (the Neon POOLED connection string) is supplied as
# an environment variable by the platform at run time. Nothing in this file mentions it.
# Migrations are NOT run on start-up; run them as a separate, deliberate step:
#   docker run --rm -e DATABASE_URL_DIRECT=<direct string> <image> python scripts/migrate.py

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Run as an ordinary user, not root.
RUN useradd --create-home --uid 10001 app
WORKDIR /app

# Dependencies first, so this layer is cached until requirements.txt changes.
# (Runtime requirements only; test tools are in requirements-dev.txt and are not installed.)
COPY requirements.txt ./
RUN pip install -r requirements.txt

# Only what the service needs. (scripts/ holds shared helpers that app/ imports, and the
# migration runner; migrations/ lets you run migrations from this same image.)
COPY app ./app
COPY scripts ./scripts
COPY migrations ./migrations

USER app

# Platforms such as Render set PORT; 8000 is the default for local runs.
EXPOSE 8000

# /health never touches the database, so a database outage cannot mark a healthy app as dead.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '8000'), timeout=3)"]

# One worker: the app is I/O-bound and uses its own database connection pool.
# `exec` makes uvicorn the main process so it receives the platform's stop signal (SIGTERM).
# --timeout-graceful-shutdown: on SIGTERM uvicorn stops taking new requests, lets running ones finish
# for at most 20 seconds, then closes the connection pool and exits. A request cut off by a later
# SIGKILL loses nothing: every database change is one transaction and is rolled back.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --timeout-graceful-shutdown 20"]
