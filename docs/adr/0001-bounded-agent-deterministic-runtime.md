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

