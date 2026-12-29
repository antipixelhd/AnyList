# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM --platform=$BUILDPLATFORM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS frontend-builder
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY frontend/ ./
RUN npm run build && npm prune --omit=dev

FROM rust:1-slim-bookworm AS read-sidecar-builder
WORKDIR /src
COPY . .
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/read-sidecar/target \
    set -eu; \
    mkdir -p /out; \
    if [ -f read-sidecar/Cargo.toml ]; then \
      cargo build --release --manifest-path read-sidecar/Cargo.toml; \
      install -m 0755 read-sidecar/target/release/anylist-read-sidecar /out/anylist-read-sidecar; \
    else \
      printf '%s\n' '#!/bin/sh' 'echo "read-sidecar was not included in this image" >&2' 'exit 127' > /out/anylist-read-sidecar; \
      chmod 0755 /out/anylist-read-sidecar; \
    fi

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
ENV TZ=UTC \
    RUST_READ_SIDECAR=0 \
    RUST_READ_HOST=127.0.0.1 \
    RUST_READ_PORT=8200 \
    RUST_READ_RAM_BUDGET_MB=64
LABEL org.anylist.slot_protocol="1"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl gosu libatomic1 libstdc++6 supervisor tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e /usr/local/bin/node /usr/local/bin/node
RUN node --version
COPY --from=ghcr.io/astral-sh/uv@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
COPY --from=read-sidecar-builder /out/anylist-read-sidecar /usr/local/bin/anylist-read-sidecar

WORKDIR /app/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

WORKDIR /app/frontend
COPY --from=frontend-builder /app/frontend/node_modules ./node_modules
COPY --from=frontend-builder /app/frontend/package.json ./

WORKDIR /app/backend
COPY backend/ ./
ARG ALEMBIC_HEADS=
RUN if [ -n "${ALEMBIC_HEADS}" ]; then \
      printf '%s\n' "${ALEMBIC_HEADS}" | tr ',' '\n' > /app/backend/.alembic-heads; \
    else \
      .venv/bin/python check_migrations.py --write-heads /app/backend/.alembic-heads; \
    fi

WORKDIR /app/frontend
COPY --from=frontend-builder /app/frontend/dist ./dist
COPY --from=frontend-builder /app/frontend/scripts/serve.mjs ./scripts/serve.mjs
COPY --from=frontend-builder /app/frontend/scripts/ssr-microcache.mjs ./scripts/ssr-microcache.mjs
COPY --from=frontend-builder /app/frontend/scripts/api-proxy-fastpath.mjs ./scripts/api-proxy-fastpath.mjs

COPY entrypoint.sh /entrypoint.sh
COPY supervisord.conf /etc/supervisor/conf.d/scrob.conf
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

# Keep per-commit metadata at the end so OS, Node, uv, Python venv, and npm runtime layers stay cached.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
LABEL org.anylist.alembic_heads="${ALEMBIC_HEADS}"

EXPOSE 7330
HEALTHCHECK --interval=15s --timeout=4s --start-period=180s --start-interval=1s --retries=3 \
  CMD curl -fsS --max-time 2 -o /dev/null http://127.0.0.1:${BACKEND_PORT:-7331}/health \
  && curl -fsS --max-time 2 -o /dev/null http://127.0.0.1:7330/login || exit 1
ENTRYPOINT ["/entrypoint.sh"]
