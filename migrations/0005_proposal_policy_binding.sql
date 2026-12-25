BEGIN;

ALTER TABLE agent_poly.agent_proposals
ADD COLUMN IF NOT EXISTS validation_policy_sha256 text;

ALTER TABLE agent_poly.agent_proposals
DROP CONSTRAINT IF EXISTS ck_agent_proposals_validation_policy_sha256;

ALTER TABLE agent_poly.agent_proposals
ADD CONSTRAINT ck_agent_proposals_validation_policy_sha256
CHECK (
    validation_policy_sha256 IS NULL
    OR validation_policy_sha256 ~ '^[0-9a-f]{64}$'
);

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0005_proposal_policy_binding')
ON CONFLICT (version) DO NOTHING;

COMMIT;
