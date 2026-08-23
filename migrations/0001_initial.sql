BEGIN;

CREATE SCHEMA IF NOT EXISTS agent_poly;
CREATE SCHEMA IF NOT EXISTS shadow;

CREATE TABLE IF NOT EXISTS agent_poly.schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS agent_poly.runtime_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    mode text NOT NULL CHECK (mode IN ('READ_ONLY', 'SHADOW')),
    started_at timestamptz,
    heartbeat_at timestamptz,
    writer_fence bigint NOT NULL DEFAULT 0,
    account_state text NOT NULL DEFAULT 'HEALTHY' CHECK (account_state IN ('HEALTHY', 'UNKNOWN')),
    positions_generation bigint NOT NULL DEFAULT 0,
    open_orders_generation bigint NOT NULL DEFAULT 0,
    cash_generation bigint NOT NULL DEFAULT 0,
    last_error text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

INSERT INTO agent_poly.runtime_state(singleton, mode)
VALUES (true, 'SHADOW')
ON CONFLICT (singleton) DO NOTHING;

CREATE TABLE IF NOT EXISTS agent_poly.writer_leases (
    lease_name text PRIMARY KEY,
    holder_id text NOT NULL,
    fence_token bigint NOT NULL,
    leased_until timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS agent_poly.markets (
    condition_id text PRIMARY KEY,
    question text NOT NULL,
    token_ids jsonb NOT NULL,
    accepting_orders boolean NOT NULL,
    closed boolean NOT NULL,
    neg_risk boolean NOT NULL,
    live_sports boolean NOT NULL,
    midpoint numeric NOT NULL,
    expected_daily_pusd numeric NOT NULL,
    minimum_capital_pusd numeric NOT NULL,
    competition numeric NOT NULL,
    event_group text,
    market_data_at timestamptz NOT NULL,
    economics_at timestamptz NOT NULL,
    end_at timestamptz NOT NULL,
    source_snapshot_id text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_markets_expected_daily
ON agent_poly.markets (expected_daily_pusd DESC, condition_id);

CREATE TABLE IF NOT EXISTS agent_poly.strategies (
    strategy_id uuid PRIMARY KEY,
    condition_id text NOT NULL REFERENCES agent_poly.markets(condition_id),
    owner text NOT NULL CHECK (owner IN ('AGENT', 'OPERATOR')),
    lifecycle text NOT NULL CHECK (lifecycle IN ('DRAFT', 'RUNNING', 'CLOSE_ONLY', 'PAUSED', 'STOPPED')),
    allocated_capital_pusd numeric NOT NULL CHECK (allocated_capital_pusd >= 0),
    expected_daily_pusd numeric NOT NULL,
    revision bigint NOT NULL DEFAULT 0,
    stopped_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_active_strategy_condition
ON agent_poly.strategies(condition_id)
WHERE lifecycle <> 'STOPPED';

CREATE TABLE IF NOT EXISTS agent_poly.positions (
    condition_id text NOT NULL,
    token_id text NOT NULL,
    quantity numeric NOT NULL CHECK (quantity >= 0),
    average_cost_pusd numeric,
    generation bigint NOT NULL,
    observed_at timestamptz NOT NULL,
    PRIMARY KEY(condition_id, token_id)
);

CREATE TABLE IF NOT EXISTS agent_poly.orders (
    local_order_id uuid PRIMARY KEY,
    intent_id uuid NOT NULL UNIQUE,
    strategy_id uuid NOT NULL REFERENCES agent_poly.strategies(strategy_id),
    condition_id text NOT NULL,
    token_id text NOT NULL,
    side text NOT NULL CHECK (side IN ('BUY', 'SELL')),
    price numeric NOT NULL CHECK (price > 0 AND price < 1),
    quantity numeric NOT NULL CHECK (quantity > 0),
    filled_quantity numeric NOT NULL DEFAULT 0 CHECK (filled_quantity >= 0),
    max_loss_pusd numeric NOT NULL CHECK (max_loss_pusd > 0),
    reserved_loss_pusd numeric NOT NULL DEFAULT 0 CHECK (reserved_loss_pusd >= 0),
    status text NOT NULL CHECK (status IN ('PENDING','LIVE','PARTIAL','FILLED','CANCEL_PENDING','CANCELLED','REJECTED','UNKNOWN')),
    platform_order_id text,
    positions_generation bigint NOT NULL,
    open_orders_generation bigint NOT NULL,
    cash_generation bigint NOT NULL,
    reason text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_platform_id
ON agent_poly.orders(platform_order_id)
WHERE platform_order_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS agent_poly.loss_budget_reservations (
    intent_id uuid PRIMARY KEY,
    amount_pusd numeric NOT NULL CHECK (amount_pusd > 0),
    state text NOT NULL CHECK (state IN ('RESERVED', 'RELEASED', 'CONSUMED')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS agent_poly.accounting_snapshots (
    snapshot_id uuid PRIMARY KEY,
    cash_pusd numeric,
    equity_pusd numeric,
    intraday_pnl_pusd numeric,
    total_exposure_pusd numeric NOT NULL,
    pnl_known boolean NOT NULL,
    captured_at timestamptz NOT NULL,
    evidence_hash text NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS agent_poly.kill_switch (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    engaged boolean NOT NULL DEFAULT false,
    revision bigint NOT NULL DEFAULT 0,
    reason text,
    actor text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

INSERT INTO agent_poly.kill_switch(singleton) VALUES (true)
ON CONFLICT (singleton) DO NOTHING;

CREATE TABLE IF NOT EXISTS agent_poly.risk_events (
    event_id uuid PRIMARY KEY,
    code text NOT NULL,
    severity text NOT NULL CHECK (severity IN ('INFO','WARNING','CRITICAL')),
    condition_id text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz
);

CREATE TABLE IF NOT EXISTS agent_poly.agent_jobs (
    job_id uuid PRIMARY KEY,
    snapshot_id text NOT NULL,
    snapshot_sha256 text NOT NULL,
    snapshot jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('QUEUED','LEASED','COMPLETED','HOLD')),
    requested_by text NOT NULL,
    idempotency_key text NOT NULL UNIQUE,
    lease_token uuid,
    leased_by text,
    leased_until timestamptz,
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    hold_reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_agent_jobs_claim
ON agent_poly.agent_jobs(status, created_at)
WHERE status IN ('QUEUED','LEASED');

CREATE TABLE IF NOT EXISTS agent_poly.agent_proposals (
    proposal_id uuid PRIMARY KEY,
    job_id uuid NOT NULL UNIQUE REFERENCES agent_poly.agent_jobs(job_id),
    decision text NOT NULL CHECK (decision IN ('HOLD','REBALANCE')),
    target_condition_ids jsonb NOT NULL,
    rationale_by_condition jsonb NOT NULL,
    portfolio_rationale text NOT NULL,
    confidence numeric NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    risk_notes jsonb NOT NULL,
    snapshot_sha256 text NOT NULL,
    model_contract_sha256 text NOT NULL,
    provider text NOT NULL,
    model_name text NOT NULL,
    input_tokens integer,
    output_tokens integer,
    estimated_cost_usd numeric,
    generated_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    validation_status text NOT NULL DEFAULT 'PENDING' CHECK (validation_status IN ('PENDING','ACCEPTED','REJECTED','EXPIRED')),
    rejection_reasons jsonb NOT NULL DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS agent_poly.provider_cooldowns (
    provider text NOT NULL,
    model_name text NOT NULL,
    cooldown_until timestamptz NOT NULL,
    reason text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(provider, model_name)
);

CREATE TABLE IF NOT EXISTS agent_poly.model_contracts (
    contract_sha256 text PRIMARY KEY,
    provider text NOT NULL,
    model_name text NOT NULL,
    base_url_origin text NOT NULL,
    contract jsonb NOT NULL,
    verified_at timestamptz NOT NULL,
    verification_status text NOT NULL CHECK (verification_status IN ('PASSED','FAILED'))
);

CREATE TABLE IF NOT EXISTS agent_poly.rotation_policies (
    policy_id text PRIMARY KEY,
    policy_sha256 text NOT NULL UNIQUE,
    policy jsonb NOT NULL,
    signature_base64 text NOT NULL,
    signature_valid boolean NOT NULL,
    valid_from timestamptz NOT NULL,
    valid_until timestamptz NOT NULL,
    installed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS agent_poly.rotation_intents (
    intent_id uuid PRIMARY KEY,
    proposal_id uuid NOT NULL UNIQUE REFERENCES agent_poly.agent_proposals(proposal_id),
    policy_id text NOT NULL REFERENCES agent_poly.rotation_policies(policy_id),
    target_condition_ids jsonb NOT NULL,
    additions jsonb NOT NULL,
    removals jsonb NOT NULL,
    close_only jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('PENDING','APPLIED','REJECTED','EXPIRED')),
    rejection_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    applied_at timestamptz
);

CREATE TABLE IF NOT EXISTS agent_poly.idempotency_keys (
    scope text NOT NULL,
    idempotency_key text NOT NULL,
    request_sha256 text NOT NULL,
    response_status integer NOT NULL,
    response_body jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY(scope, idempotency_key)
);

CREATE TABLE IF NOT EXISTS agent_poly.audit_log (
    sequence_id bigserial PRIMARY KEY,
    audit_id uuid NOT NULL UNIQUE,
    actor text NOT NULL,
    action text NOT NULL,
    entity_type text NOT NULL,
    entity_id text NOT NULL,
    result text NOT NULL CHECK (result IN ('SUCCESS','DENIED','ERROR')),
    request_id text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_audit_log_created
ON agent_poly.audit_log(created_at DESC, sequence_id DESC);

CREATE TABLE IF NOT EXISTS agent_poly.outbox (
    event_id uuid PRIMARY KEY,
    topic text NOT NULL,
    aggregate_id text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    published_at timestamptz
);

CREATE TABLE IF NOT EXISTS shadow.orders (
    shadow_order_id text PRIMARY KEY,
    platform_order_id text NOT NULL UNIQUE,
    local_order_id text NOT NULL UNIQUE,
    intent jsonb NOT NULL,
    condition_id text NOT NULL,
    token_id text NOT NULL,
    side text NOT NULL CHECK (side IN ('BUY','SELL')),
    price numeric NOT NULL,
    quantity numeric NOT NULL,
    remaining_quantity numeric NOT NULL,
    state text NOT NULL CHECK (state IN ('LIVE','PARTIAL','FILLED','CANCELLED')),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS shadow.fills (
    fill_id text PRIMARY KEY,
    shadow_order_id text NOT NULL REFERENCES shadow.orders(shadow_order_id),
    quantity numeric NOT NULL CHECK (quantity > 0),
    price numeric NOT NULL CHECK (price > 0 AND price < 1),
    fee_pusd numeric NOT NULL DEFAULT 0,
    filled_at timestamptz NOT NULL
);

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0001_initial')
ON CONFLICT (version) DO NOTHING;

COMMIT;
