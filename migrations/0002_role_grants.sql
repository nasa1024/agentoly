BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_poly_api') THEN
        CREATE ROLE agent_poly_api NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_poly_runtime') THEN
        CREATE ROLE agent_poly_runtime NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_poly_worker') THEN
        CREATE ROLE agent_poly_worker NOLOGIN;
    END IF;
END
$$;

GRANT CONNECT ON DATABASE agent_poly TO agent_poly_api, agent_poly_runtime, agent_poly_worker;
GRANT USAGE ON SCHEMA agent_poly TO agent_poly_api, agent_poly_runtime, agent_poly_worker;
GRANT USAGE ON SCHEMA shadow TO agent_poly_runtime;

GRANT SELECT ON ALL TABLES IN SCHEMA agent_poly TO agent_poly_api;
GRANT INSERT, UPDATE ON agent_poly.agent_jobs TO agent_poly_api;
GRANT INSERT, SELECT ON agent_poly.idempotency_keys TO agent_poly_api;
GRANT INSERT ON agent_poly.audit_log TO agent_poly_api;
GRANT USAGE, SELECT ON SEQUENCE agent_poly.audit_log_sequence_id_seq TO agent_poly_api;
GRANT UPDATE ON agent_poly.kill_switch, agent_poly.strategies TO agent_poly_api;

GRANT SELECT, UPDATE ON agent_poly.agent_jobs TO agent_poly_worker;
GRANT INSERT, SELECT ON agent_poly.agent_proposals TO agent_poly_worker;
GRANT SELECT, INSERT, UPDATE ON agent_poly.provider_cooldowns TO agent_poly_worker;
GRANT INSERT, SELECT ON agent_poly.model_contracts TO agent_poly_worker;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA agent_poly TO agent_poly_runtime;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA agent_poly TO agent_poly_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA shadow TO agent_poly_runtime;

ALTER DEFAULT PRIVILEGES IN SCHEMA agent_poly GRANT SELECT ON TABLES TO agent_poly_api;
ALTER DEFAULT PRIVILEGES IN SCHEMA agent_poly
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO agent_poly_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA shadow
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO agent_poly_runtime;

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0002_role_grants')
ON CONFLICT (version) DO NOTHING;

COMMIT;

