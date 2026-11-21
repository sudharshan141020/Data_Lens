FROM python:3.12-slim

# Avoid buffering so logs appear immediately in docker compose logs.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install system deps that pandas/scipy/openpyxl may need at runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       gcc libffi-dev libopenblas-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Dev requirements are NOT installed here — they belong in CI and local
# development, not in the deployed API image.
COPY app/ ./app/
COPY run.py ./

# A non-root user so the container does not run as root by default.
RUN useradd -m -u 1000 datalens \
    && chown -R datalens:datalens /app
USER datalens

EXPOSE 8000

# Default command: API server only. Workers are started separately by
# docker compose (the worker service shares this image but runs a
# different command).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
