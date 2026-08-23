BEGIN;

ALTER TABLE agent_poly.markets
ADD COLUMN IF NOT EXISTS token_midpoints jsonb;

UPDATE agent_poly.markets
SET token_midpoints = jsonb_build_array(midpoint, 1 - midpoint)
WHERE token_midpoints IS NULL;

ALTER TABLE agent_poly.markets
ALTER COLUMN token_midpoints SET NOT NULL;

CREATE TABLE IF NOT EXISTS agent_poly.runtime_book_generations (
    token_id text NOT NULL,
    generation text NOT NULL,
    observed_at timestamptz NOT NULL,
    best_bid numeric,
    best_ask numeric,
    bid_quantity numeric NOT NULL DEFAULT 0 CHECK (bid_quantity >= 0),
    ask_quantity numeric NOT NULL DEFAULT 0 CHECK (ask_quantity >= 0),
    consumed_quantity numeric NOT NULL DEFAULT 0 CHECK (consumed_quantity >= 0),
    payload_sha256 text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(token_id, generation)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_open_order_slot
ON agent_poly.orders(strategy_id, token_id, side)
WHERE status IN ('PENDING','LIVE','PARTIAL','CANCEL_PENDING','UNKNOWN');

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0003_shadow_execution')
ON CONFLICT (version) DO NOTHING;

COMMIT;
