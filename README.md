# Agent-Poly

Agent-Poly is an independent successor to `poly-provider`. A bounded Deep Agents worker may
select a small target portfolio from a frozen public-market snapshot, while every pricing,
capital, risk, lifecycle, reconciliation, and execution decision remains deterministic.

The repository is SHADOW-only by default. It contains no production credentials, imports no
legacy runtime, and does not mount or write the legacy database. A future LIVE adapter is an
explicitly separate acceptance and authorization step.

## Safety contract

- The agent receives one immutable Top-20 candidate snapshot and returns structured selection
  advice. It has no filesystem, shell, network tool, subagent, memory, order, or risk tool.
- Model/provider failure becomes `HOLD`; no automatic provider fallback is allowed.
- Runtime applies proposals only through a verified offline-signed rotation envelope.
- UNKNOWN orders freeze the account. Unconfirmed cancellation retains reservation. CLOSE_ONLY
  may sell only evidenced inventory. Every new BUY re-checks all final-boundary gates.
- SHADOW execution has compile-time/runtime tripwires against submit, cancel, or heartbeat calls.

## Local development

```bash
uv sync --frozen
uv run pytest
uv run ruff check .
uv run ruff format --check .
npm --prefix frontend ci
npm --prefix frontend run typecheck
npm --prefix frontend run build
```

Copy `.env.example` to a local, untracked environment file and use only Agent-Poly-specific
secrets. The API and frontend are exposed on loopback ports `8820` and `3820` by the local
Compose file. Postgres has no host port.

## Processes

- `agent-poly-api`: FastAPI V2 read/control API; never runs models or trading loops.
- `agent-poly-runtime`: sole deterministic writer and SHADOW simulator.
- `agent-poly-worker`: single-concurrency Deep Agents job consumer.
- `frontend`: same-origin operator UI and server-side control-token BFF.

See `docs/adr/` for the locked source baseline and safety decisions.

