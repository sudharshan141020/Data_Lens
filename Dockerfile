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

COPY app/ ./app/
COPY migrations/ ./migrations/
COPY alembic.ini ./
COPY run.py ./

# The data directory must exist in the image, owned by the runtime user: docker
# seeds a fresh named volume from the image path, and a directory docker has to
# create itself is root-owned -- so without this the non-root user cannot write
# a single share payload or dataset file into the volume.
RUN useradd -m -u 1000 datalens \
    && mkdir -p /app/data \
    && chown -R datalens:datalens /app
USER datalens

EXPOSE 8000

# Default command: API server only. Workers are started separately by
# docker compose (the worker service shares this image but runs a
# different command).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
