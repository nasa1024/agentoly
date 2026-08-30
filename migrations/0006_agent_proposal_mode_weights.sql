BEGIN;

ALTER TABLE agent_poly.agent_proposals
ADD COLUMN IF NOT EXISTS mode text;

ALTER TABLE agent_poly.agent_proposals
ADD COLUMN IF NOT EXISTS relative_weights jsonb;

-- Old HOLD rows can be reconstructed exactly. Old REBALANCE rows did not persist the
-- operator-supplied Provider mode or weights, so they remain readable with a conservative,
-- deterministic equal-weight placeholder but cannot remain publishable.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM agent_poly.agent_proposals
        WHERE (mode IS NULL OR relative_weights IS NULL)
          AND CASE
              WHEN jsonb_typeof(target_condition_ids) IS DISTINCT FROM 'array' THEN true
              WHEN jsonb_typeof(rejection_reasons) IS DISTINCT FROM 'array' THEN true
              WHEN decision = 'HOLD' THEN jsonb_array_length(target_condition_ids) <> 0
              ELSE jsonb_array_length(target_condition_ids) NOT BETWEEN 1 AND 3
          END
    ) THEN
        RAISE EXCEPTION
            'legacy agent proposal shape is invalid; migration rolled back without rewriting audit history';
    END IF;
END;
$$;

UPDATE agent_poly.agent_proposals
SET
    mode = CASE decision
        WHEN 'HOLD' THEN 'HOLD'
        ELSE 'CAUTIOUS'
    END,
    relative_weights = CASE
        WHEN decision = 'HOLD' THEN '[]'::jsonb
        WHEN jsonb_array_length(target_condition_ids) = 1 THEN '["1"]'::jsonb
        WHEN jsonb_array_length(target_condition_ids) = 2 THEN '["0.5","0.5"]'::jsonb
        ELSE '["0.333333333333333333","0.333333333333333333","0.333333333333333334"]'::jsonb
    END,
    validation_status = CASE
        WHEN decision = 'REBALANCE' AND validation_status IN ('PENDING','ACCEPTED')
            THEN 'REJECTED'
        ELSE validation_status
    END,
    rejection_reasons = CASE
        WHEN decision = 'REBALANCE'
             AND NOT rejection_reasons @> '["LEGACY_PROVIDER_BINDING_MISSING"]'::jsonb
            THEN rejection_reasons || '["LEGACY_PROVIDER_BINDING_MISSING"]'::jsonb
        ELSE rejection_reasons
    END
WHERE mode IS NULL OR relative_weights IS NULL;

ALTER TABLE agent_poly.agent_proposals
ALTER COLUMN mode SET NOT NULL;

ALTER TABLE agent_poly.agent_proposals
ALTER COLUMN relative_weights SET NOT NULL;

ALTER TABLE agent_poly.agent_proposals
DROP CONSTRAINT IF EXISTS ck_agent_proposals_mode;

ALTER TABLE agent_poly.agent_proposals
ADD CONSTRAINT ck_agent_proposals_mode
CHECK (mode IN ('NORMAL','CAUTIOUS','HOLD'));

ALTER TABLE agent_poly.agent_proposals
DROP CONSTRAINT IF EXISTS ck_agent_proposals_mode_decision_binding;

ALTER TABLE agent_poly.agent_proposals
ADD CONSTRAINT ck_agent_proposals_mode_decision_binding
CHECK (
    (mode = 'HOLD' AND decision = 'HOLD')
    OR (mode IN ('NORMAL','CAUTIOUS') AND decision = 'REBALANCE')
);

ALTER TABLE agent_poly.agent_proposals
DROP CONSTRAINT IF EXISTS ck_agent_proposals_target_weight_binding;

ALTER TABLE agent_poly.agent_proposals
ADD CONSTRAINT ck_agent_proposals_target_weight_binding
CHECK (
    jsonb_typeof(target_condition_ids) = 'array'
    AND jsonb_typeof(relative_weights) = 'array'
    AND jsonb_array_length(target_condition_ids) = jsonb_array_length(relative_weights)
    AND (
        (mode = 'HOLD' AND jsonb_array_length(target_condition_ids) = 0)
        OR (
            mode IN ('NORMAL','CAUTIOUS')
            AND jsonb_array_length(target_condition_ids) BETWEEN 1 AND 3
        )
    )
);

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0006_agent_proposal_mode_weights')
ON CONFLICT (version) DO NOTHING;

COMMIT;
