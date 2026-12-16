FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/root/.local/bin:${PATH}" \
    UV_HTTP_TIMEOUT=180 \
    UV_HTTP_RETRIES=5

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN curl -LsSf https://astral.sh/uv/install.sh | sh

COPY backend/pyproject.toml backend/uv.lock /app/backend/
WORKDIR /app/backend
RUN uv sync --frozen --no-dev

COPY backend /app/backend

RUN mkdir -p /app/data/projects

EXPOSE 8000

ENV PYTHONPATH=/app

# No Server header; access lines come from backend.access (with request id) instead of uvicorn.
CMD ["uv", "run", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--no-access-log"]
