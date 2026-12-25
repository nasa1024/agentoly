# ADR 0001: Bounded Agent, Deterministic Runtime

Status: accepted

Agent-Poly uses Deep Agents only to select up to three condition IDs from a frozen, deterministic
Top-20 snapshot. The model cannot set price, size, capital, loss limits, policy, lifecycle, orders,
PnL, or Kill Switch state. It receives no tools and has no persistent memory.

The application validates every proposal against current data and an offline Ed25519-signed
`RotationPolicyV1`. Only the deterministic runtime may create a `RotationIntent`; only the sole
runtime writer may turn that intent into lifecycle or execution changes.

Any missing evidence, stale generation, signature mismatch, provider error, parsing error,
budget exhaustion, timeout, or ambiguous order becomes HOLD or UNKNOWN. Exits remain available
when a policy expires, but new BUY admission does not.

An optional proposal-only `poly-provider` adapter may encode an already validated proposal, but it
is disabled by default and is not invoked by the SHADOW runtime. Its wire schema contains only
condition IDs, relative weights, `NORMAL`/`CAUTIOUS`/`HOLD`, TTL, snapshot hash, and a pinned policy hash. It
uses a dedicated HMAC secret file and never accepts or sends the provider Operator Password,
prices, absolute sizes, cancels, limits, credentials, or execution cadence. Enabling automatic
publication remains a separate deployment and acceptance decision.

The only supported publication seam is an explicit one-shot caller (the
`agent-poly-provider-proposal` command or its application service). The background runtime never
invokes it. The caller supplies only a proposal ID. `NORMAL`, `CAUTIOUS`, or `HOLD`, exact target
IDs, and ordered relative weights are model-owned fields persisted in that proposal and cannot be
overridden at publication time. The SHA-256 of the SignedRotationPolicy verified by the compiler
also remains binding. A mismatch with the configured Provider policy pin fails closed. Successful
responses are durably cached under the same proposal idempotency key. Before network delivery, a
separate non-terminal claim durably pins that key to the exact request hash; an unknown delivery may
only be replayed explicitly with the same request and key.

The in-repository SHADOW compiler is intentionally a different seam. It derives the internal
`HOLD`/`REBALANCE` action from mode and continues to allocate with signed rotation-policy limits; it
does not apply Provider `NORMAL`/`CAUTIOUS` semantics or proposal relative weights. A staged
Agent-SHADOW comparison is therefore selection evidence, not proof that the Provider publication
allocation path has run.

Agent `HOLD` retains its deterministic no-action meaning across the bridge: it carries no targets,
does not remove or reconfigure existing Provider strategies, and does not request a quote tick.
This does not weaken the Provider's independent Kill Switch, health, risk, reconciliation, or
autonomous enforcement paths; those remain free to block new risk and perform their pre-authorized
safety actions.

`snapshot_sha256` is the deterministic compiler's lineage binding for the exact Agent snapshot it
validated. The proposal HMAC covers that value and `poly-provider` echoes it for audit correlation,
but the Provider does not possess, parse, recompute, or independently freshness-check the Agent
snapshot. It must never be presented as Provider-verified market-snapshot proof; Provider admission
continues to rely on its own current market, scan-candidate, economics, risk, and account evidence.
