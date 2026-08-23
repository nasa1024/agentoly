# ADR 0003: Provider-Neutral Model Contract

Status: accepted

The default integration is an OpenAI-compatible `ChatOpenAI` adapter configured by explicit
model, base URL, and secret-file API key. A provider/model has no default and must pass the model
contract probe before use. Internal SDK retries and automatic model fallback are disabled.

A job is limited to two actual model calls, eight graph recursions, 90 seconds total, 1200 output
tokens, and 32 KiB input. 429, timeout, and provider 5xx responses establish a cooldown and return
HOLD. The durable application job ledger, rather than LangGraph memory/checkpoints, is the source
of truth.

