FROM python:3.12-slim

# Unprivileged runtime user (docs/security.md, "Containers"). Override the ids to match the
# owner of a bind-mounted data directory: `APP_UID=$(id -u) APP_GID=$(id -g) docker compose build`.
ARG APP_UID=10001
ARG APP_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_HTTP_TIMEOUT=180 \
    UV_HTTP_RETRIES=5 \
    UV_INSTALL_DIR=/usr/local/bin \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --system --gid "${APP_GID}" app \
    && useradd --system --uid "${APP_UID}" --gid app --home-dir /home/app --create-home \
       --shell /usr/sbin/nologin app

WORKDIR /app

RUN curl -LsSf https://astral.sh/uv/install.sh | sh

COPY backend/pyproject.toml backend/uv.lock /app/backend/
WORKDIR /app/backend
RUN uv sync --frozen --no-dev && rm -rf /root/.cache/uv

# Code and virtualenv stay owned by root (read-only for the app user); only the data directory
# (uploaded files) and the model cache are writable.
COPY backend /app/backend

RUN mkdir -p /app/data /app/models/huggingface \
    && chown -R app:app /app/data /app/models

ENV PYTHONPATH=/app \
    PATH="/app/backend/.venv/bin:${PATH}" \
    HOME=/home/app \
    HF_HOME=/app/models/huggingface \
    XDG_CACHE_HOME=/tmp/cache

USER app:app

EXPOSE 8000

# No Server header; access lines come from backend.access (with request id) instead of uvicorn.
# The virtualenv is called directly: `uv run` would try to sync (write) it at start.
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--no-access-log"]
