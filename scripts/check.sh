#!/usr/bin/env bash
set -euo pipefail

uv sync --frozen --all-groups
uv run ruff check .
uv run ruff format --check .
uv run pytest
npm --prefix frontend ci
npm --prefix frontend run typecheck
npm --prefix frontend run build
docker compose -p agent-poly-check \
  --env-file deploy/.env.shadow \
  -f deploy/compose.shadow.yml config --quiet

