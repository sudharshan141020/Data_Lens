# Build stage: produce the frontend static bundle
FROM node:20-slim AS frontend-build

WORKDIR /app

# Prefer the lockfile's resolution; fallback to npm install if no lockfile.
COPY frontend/package-lock.json frontend/package.json ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi

COPY frontend/ ./
RUN npm run build:static 2>/dev/null || npm run build

# Runtime stage: nothing to run here — the API server serves these files.
# This stage exists so the build is cached and reproducible.
FROM scratch AS frontend-assets
COPY --from=frontend-build /app/dist /assets
