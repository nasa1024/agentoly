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
- The optional `poly-provider` bridge is disabled by default and is not wired into the SHADOW
  runtime loop. It can serialize only the accepted proposal's model-selected condition IDs,
  ordered relative weights, `NORMAL`/`CAUTIOUS`/`HOLD` mode, TTL, and evidence hashes under a
  dedicated HMAC; it never receives an Operator Password.
  `HOLD` is a no-op that preserves the current Provider portfolio; it cannot encode removals,
  lifecycle changes, or a quote tick. Provider-owned safety enforcement remains independent.
  The snapshot hash is signed audit lineage from the deterministic compiler, not an independently
  verified `poly-provider` market-snapshot attestation.
- UNKNOWN orders freeze the account. Unconfirmed cancellation retains reservation. CLOSE_ONLY
  may sell only evidenced inventory. Every new BUY re-checks all final-boundary gates.
- SHADOW execution has compile-time/runtime tripwires against submit, cancel, or heartbeat calls.

## Explicit Provider publication

The `poly-provider` bridge is an opt-in, one-shot operation. It is never called by
`agent-poly-runtime` or any background scheduler. Keep `AGENT_POLY_POLY_PROVIDER_PROPOSAL_ENABLED`
false unless a separately reviewed deployment has mounted the dedicated HMAC secret and pinned the
exact Provider policy hash.

After a proposal has been deterministically compiled as `ACCEPTED`, an operator may publish it
explicitly:

```bash
AGENT_POLY_PROCESS_ROLE=runtime \
AGENT_POLY_POLY_PROVIDER_PROPOSAL_ENABLED=true \
agent-poly-provider-proposal \
  --proposal-id 123e4567-e89b-12d3-a456-426614174000
```

The command accepts no decision or weight overrides. Mode, targets, and ordered relative weights
come only from the stored `ACCEPTED` proposal; the publisher derives the narrower internal
`HOLD`/`REBALANCE` action from that mode. `HOLD` has no targets or weights and cannot remove or
reconfigure Provider strategies. The publisher binds the request to the policy hash recorded when
the signed policy was verified, durably pins the exact request hash before delivery, and persists a
successful response separately for local replay. An unknown delivery is not recorded as success:
an explicit retry must reproduce the pinned request and reuse `agent-poly:<proposal-id>`. The bridge
does not retry in the background or generate a new key.

The local SHADOW `ProposalCompiler` remains a separate deterministic selection path: it derives
only `HOLD`/`REBALANCE` and allocates from the signed rotation policy. It does not currently consume
Provider mode or relative weights. Therefore Agent-SHADOW comparisons must not be reported as an
end-to-end validation of Provider `NORMAL`/`CAUTIOUS` weighting.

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
