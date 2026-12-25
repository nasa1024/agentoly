BEGIN;

ALTER TABLE agent_poly.markets
ADD COLUMN IF NOT EXISTS token_best_bids jsonb;

ALTER TABLE agent_poly.markets
ADD COLUMN IF NOT EXISTS token_best_asks jsonb;

ALTER TABLE agent_poly.markets
ADD COLUMN IF NOT EXISTS token_tick_sizes jsonb;

-- These three fields form one current-book evidence set. Legacy rows intentionally remain NULL
-- and therefore fail the deterministic quoteability gate until refreshed by a public scan.
ALTER TABLE agent_poly.markets
DROP CONSTRAINT IF EXISTS ck_markets_token_quote_evidence_all_or_none;

ALTER TABLE agent_poly.markets
ADD CONSTRAINT ck_markets_token_quote_evidence_all_or_none
CHECK (
    (token_best_bids IS NULL AND token_best_asks IS NULL AND token_tick_sizes IS NULL)
    OR
    (token_best_bids IS NOT NULL AND token_best_asks IS NOT NULL AND token_tick_sizes IS NOT NULL)
);

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0009_market_quote_evidence')
ON CONFLICT (version) DO NOTHING;

COMMIT;
