# syntax=docker/dockerfile:1.7
FROM python:3.12-slim-bookworm AS builder

ARG UV_VERSION=0.11.7
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

RUN pip install --no-cache-dir "uv==${UV_VERSION}"
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm AS runtime

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN groupadd --gid 10001 agentpoly \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin agentpoly

WORKDIR /app
COPY --from=builder --chown=agentpoly:agentpoly /app/.venv /app/.venv
COPY --chown=agentpoly:agentpoly src ./src
COPY --chown=agentpoly:agentpoly migrations ./migrations
COPY --chown=agentpoly:agentpoly README.md ./README.md

USER 10001:10001
ENTRYPOINT []
CMD ["agent-poly-api"]
