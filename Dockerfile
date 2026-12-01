# Build the React dashboard, then package it with the long-running Python API/engine.
FROM node:22-bookworm-slim AS frontend-build
WORKDIR /build/frontend
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN corepack pnpm install --frozen-lockfile
COPY frontend/ ./
RUN corepack pnpm build

FROM python:3.11-slim AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 APP_ENV=production HOST=0.0.0.0
WORKDIR /app
COPY backend/ /app/backend/
RUN pip install --no-cache-dir /app/backend
COPY --from=frontend-build /build/frontend/dist /app/frontend/dist
WORKDIR /app/backend
RUN mkdir -p /var/data/data /var/data/data/ticks
ENV DATABASE_URL=sqlite+aiosqlite:////var/data/tradebot.db
EXPOSE 10000
CMD ["python", "-m", "src.main"]
