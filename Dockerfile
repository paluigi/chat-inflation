# syntax=docker/dockerfile:1.7
# Stage 1 — compile the TypeScript front end to static ES modules.
FROM node:22-alpine AS web
WORKDIR /build
COPY web/package.json web/package-lock.json* ./
RUN npm install --ignore-scripts --no-audit --no-fund
COPY web/tsconfig.json ./
COPY web/src ./src
COPY web/index.html web/styles.css ./
RUN npm run build

# Stage 2 — Python environment with uv (no dev dependencies).
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

# Stage 3 — runtime.
FROM python:3.12-slim-bookworm
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 CHAT_INFLATION_SCHEDULER=1
RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY --from=web /build/index.html /build/styles.css ./web/
COPY --from=web /build/js ./web/js
COPY pyproject.toml README.md LICENSE ./
COPY config ./config
COPY src ./src
RUN mkdir -p data && chown -R app:app /app
USER app
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
  CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5).status == 200 else 1)"
CMD ["chat-inflation", "serve"]
