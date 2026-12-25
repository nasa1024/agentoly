BEGIN;

-- Immutable lineage for every complete public market scan.  The mutable `markets` table below
-- remains a current projection for admission/listing, while this table is the source of truth
-- for replaying an exact FrozenCandidateSnapshot (including order and current_condition_ids).
CREATE TABLE IF NOT EXISTS agent_poly.market_snapshots (
    snapshot_sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id text NOT NULL UNIQUE,
    snapshot_sha256 text NOT NULL,
    snapshot jsonb NOT NULL,
    generated_at timestamptz NOT NULL,
    inserted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT ck_market_snapshots_id_length
        CHECK (length(snapshot_id) BETWEEN 1 AND 100),
    CONSTRAINT ck_market_snapshots_sha256
        CHECK (snapshot_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_market_snapshots_payload_id
        CHECK (snapshot->>'snapshot_id' = snapshot_id),
    CONSTRAINT ck_market_snapshots_payload_generated_at
        CHECK ((snapshot->>'generated_at')::timestamptz = generated_at)
);

CREATE INDEX IF NOT EXISTS idx_market_snapshots_latest
ON agent_poly.market_snapshots (snapshot_sequence DESC);

CREATE OR REPLACE FUNCTION agent_poly.reject_market_snapshot_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'MARKET_SNAPSHOT_APPEND_ONLY' USING ERRCODE = '55000';
END;
$$;

DROP TRIGGER IF EXISTS market_snapshots_append_only ON agent_poly.market_snapshots;
CREATE TRIGGER market_snapshots_append_only
BEFORE UPDATE OR DELETE ON agent_poly.market_snapshots
FOR EACH ROW EXECUTE FUNCTION agent_poly.reject_market_snapshot_mutation();

-- 0002 grants broad rights only to tables that existed at that point. Grant access explicitly for
-- this table/identity sequence so the runtime role can publish snapshots after this migration.
GRANT SELECT, INSERT ON agent_poly.market_snapshots TO agent_poly_runtime;
GRANT SELECT ON agent_poly.market_snapshots TO agent_poly_api;
GRANT USAGE, SELECT ON SEQUENCE agent_poly.market_snapshots_snapshot_sequence_seq
TO agent_poly_runtime;

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0010_market_snapshots')
ON CONFLICT (version) DO NOTHING;

COMMIT;
