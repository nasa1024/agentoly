BEGIN;

ALTER TABLE agent_poly.markets
ADD COLUMN IF NOT EXISTS reward_min_size numeric;

ALTER TABLE agent_poly.markets
ADD COLUMN IF NOT EXISTS reward_max_spread numeric;

-- Legacy minimum_capital_pusd and midpoint are derived/local values, not the original official
-- rewards.min_size and rewards.max_spread fields with source lineage. Do not reverse calculations
-- or infer spread evidence from them. Existing rows intentionally remain NULL and fail closed
-- until a fresh public scan persists the official fields. reward_max_spread stores a normalized
-- price-distance fraction: the official cent/percentage-point payload is always divided by 100.

ALTER TABLE agent_poly.markets
DROP CONSTRAINT IF EXISTS ck_markets_reward_min_size;

ALTER TABLE agent_poly.markets
ADD CONSTRAINT ck_markets_reward_min_size
CHECK (reward_min_size IS NULL OR reward_min_size > 0);

ALTER TABLE agent_poly.markets
DROP CONSTRAINT IF EXISTS ck_markets_reward_max_spread;

ALTER TABLE agent_poly.markets
ADD CONSTRAINT ck_markets_reward_max_spread
CHECK (
    reward_max_spread IS NULL
    OR (reward_max_spread > 0 AND reward_max_spread <= 1)
);

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0007_reward_min_size')
ON CONFLICT (version) DO NOTHING;

COMMIT;
