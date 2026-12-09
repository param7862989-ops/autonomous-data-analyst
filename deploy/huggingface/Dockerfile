# syntax=docker/dockerfile:1.7
# A Hugging Face Docker Space: the website, the API and PostgreSQL in one container, built from
# the public GitHub repository. Upload this file and README.md to the Space (see
# docs/DEPLOYMENT.md). Hugging Face runs it as uid 1000 and sends traffic to port 7860.

# --- Source: the repository at REF. The ADD re-downloads the latest commit's metadata on every
# build, so a rebuild picks up new pushes instead of a cached clone.
FROM python:3.12-slim-bookworm AS source
ARG REPO=https://github.com/param7862989-ops/autonomous-data-analyst.git
ARG REF=main
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ADD https://api.github.com/repos/param7862989-ops/autonomous-data-analyst/commits/${REF} /tmp/commit.json
RUN git clone --depth 1 --branch "$REF" "$REPO" /src && rm -rf /src/.git

# --- Frontend: the Next.js standalone server. /api is proxied to the API inside the container.
FROM node:24-bookworm-slim AS frontend
WORKDIR /app
COPY --from=source /src/frontend/package.json /src/frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY --from=source /src/frontend/ ./
ENV BACKEND_INTERNAL_URL=http://127.0.0.1:8000 \
    NEXT_TELEMETRY_DISABLED=1
RUN npm run build

# --- Backend: dependencies from uv.lock.
FROM python:3.12-slim-bookworm AS backend
COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/backend/.venv
WORKDIR /app/backend
COPY --from=source /src/backend/pyproject.toml /src/backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY --from=source /src/backend/alembic.ini ./
COPY --from=source /src/backend/migrations ./migrations
COPY --from=source /src/backend/app ./app

# --- Runtime.
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends postgresql \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 user
COPY --from=node:24-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=backend --chown=user /app/backend /app/backend
COPY --from=frontend --chown=user /app/.next/standalone /app/frontend
COPY --from=source --chown=user /src/deploy/huggingface/start.sh /app/start.sh
ENV PATH="/app/backend/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1
USER user
EXPOSE 7860
CMD ["bash", "/app/start.sh"]
