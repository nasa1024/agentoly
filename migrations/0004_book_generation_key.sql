BEGIN;

DO $$
DECLARE
    key_columns text[];
BEGIN
    SELECT array_agg(attribute.attname ORDER BY key.ordinality)
    INTO key_columns
    FROM pg_constraint AS constraint_record
    CROSS JOIN LATERAL unnest(constraint_record.conkey) WITH ORDINALITY AS key(attnum, ordinality)
    JOIN pg_attribute AS attribute
      ON attribute.attrelid = constraint_record.conrelid
     AND attribute.attnum = key.attnum
    WHERE constraint_record.conrelid = 'agent_poly.runtime_book_generations'::regclass
      AND constraint_record.contype = 'p';

    IF key_columns = ARRAY['token_id']::text[] THEN
        ALTER TABLE agent_poly.runtime_book_generations
        DROP CONSTRAINT runtime_book_generations_pkey;
        ALTER TABLE agent_poly.runtime_book_generations
        ADD PRIMARY KEY(token_id, generation);
    END IF;
END
$$;

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0004_book_generation_key')
ON CONFLICT (version) DO NOTHING;

COMMIT;
