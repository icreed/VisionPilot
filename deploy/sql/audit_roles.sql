-- Database roles that make audit_logs append-only at the database level (X-17).
-- Run once per environment as a superuser or the database owner, after `alembic upgrade head`.
-- Replace the passwords with values from your secret manager. Never commit real ones.
--
-- visionpilot_app: what the API and workers connect as. Can add and read audit rows only.
-- visionpilot_erasure: used only by the tenant erasure job, which deletes audit rows after the
--   legal-hold checks (services/compliance.py). Give it its own DATABASE_URL for that job.

CREATE ROLE visionpilot_app LOGIN PASSWORD 'change-me';
CREATE ROLE visionpilot_erasure LOGIN PASSWORD 'change-me-too';

GRANT USAGE ON SCHEMA public TO visionpilot_app, visionpilot_erasure;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO visionpilot_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO visionpilot_app;

-- The one table the app role may not change or remove rows from.
REVOKE UPDATE, DELETE, TRUNCATE ON audit_logs FROM visionpilot_app;

-- The erasure role needs the same table access plus DELETE on audit_logs.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO visionpilot_erasure;
REVOKE UPDATE, TRUNCATE ON audit_logs FROM visionpilot_erasure;

-- Tables created by later migrations: repeat the audit_logs REVOKE after `ALTER DEFAULT
-- PRIVILEGES` is set up, or re-run this file. audit_logs itself is never recreated.

-- Check (as visionpilot_app) that both of these fail with "permission denied":
--   UPDATE audit_logs SET action = 'x';
--   DELETE FROM audit_logs;
