-- The catalog's database, its three base roles and the issuer, as the platform's DBA creates them (ADR 0230 §8,
-- docs/OPERATORS.md § 9). Run as the server's superuser on every install of the fixture, on an empty server and on one
-- that already holds them, so every statement converges: a role or the database is created only where missing, and each
-- role's attributes and password, the database's owner, its connect grants and the other databases' are set again on
-- every run.
--
-- Nobody logs in as a base role: every session is a credential the store's database engine issues, a login role of its
-- own that expires, made by the issuer as a member of one base role. The issuer may grant the base roles (ADMIN) but
-- neither acts as one nor inherits what one may do (INHERIT FALSE, SET FALSE), and it is a member of no role it creates
-- (`createrole_self_grant` unset), so its own login reaches no record.
--
-- The issuer holds no right to signal a session. Ending another role's session takes `pg_signal_backend`, which the
-- ender holds: a role nobody logs in as, owning the one function the issuer may call. The function ends the sessions on
-- the catalog's database whose login role no longer exists and takes no argument, so the issuer names no session it
-- ends. The engine drops a credential's role and then calls it, at every revocation and at every issue, each set in one
-- transaction (OpenBao 2.2.0's postgres plugin runs a statement set so). Postgres takes no lock on a role at login, so a
-- drop refuses no login until it commits: a session that logs in between the drop and its commit is ended by the next
-- issue or revocation (pinned by services/catalog/tests/test_the_catalogs_database_credential_is_renewed_without_a_restart.py).
--
-- psql variables (-v): migrator, catalog, maintenance, issuer, ender (the role names), database (the catalog's
-- database), and issuer_password_file (the file holding the issuer's password).
\set ON_ERROR_STOP on
\set issuer_password `cat :'issuer_password_file'`

SELECT format('CREATE ROLE %I', role)
FROM unnest(ARRAY[:'migrator', :'catalog', :'maintenance', :'issuer', :'ender']) AS role
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role) \gexec

-- No role but the server's superuser may create databases, only the migrator owns anything, and only the issuer creates roles.
ALTER ROLE :"migrator" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
ALTER ROLE :"catalog" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
ALTER ROLE :"maintenance" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
ALTER ROLE :"issuer" LOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'issuer_password';
ALTER ROLE :"issuer" RESET createrole_self_grant;
ALTER ROLE :"ender" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
GRANT :"migrator", :"catalog", :"maintenance" TO :"issuer" WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;
GRANT pg_signal_backend TO :"ender";
REVOKE pg_signal_backend FROM :"issuer";

SELECT format('CREATE DATABASE %I OWNER %I', :'database', :'migrator')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'database') \gexec

ALTER DATABASE :"database" OWNER TO :"migrator";
REVOKE ALL ON DATABASE :"database" FROM PUBLIC;
-- The issuer connects to make and drop the credentials; a credential connects through its base role's grant.
GRANT CONNECT ON DATABASE :"database" TO :"catalog", :"maintenance", :"issuer";

-- A credential reaches only the catalog's database: PUBLIC's default CONNECT would let it into every other database the
-- server holds (measured 2026-11-28: an issued role connected to `postgres`), so it is taken from each. The superuser,
-- who owns the server's own databases and OpenFGA's, keeps its access.
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', datname)
FROM pg_database
WHERE datname <> :'database' AND datallowconn \gexec

-- The function the engine calls, in the catalog's database, where its sessions are. It reads the server's sessions once
-- per transaction unless told to read them again, so it clears that snapshot first; a backend with no login role
-- (autovacuum, the background workers) is no credential's and is left alone.
\connect :"database"
CREATE SCHEMA IF NOT EXISTS rask_revocation AUTHORIZATION :"ender";
ALTER SCHEMA rask_revocation OWNER TO :"ender";
REVOKE ALL ON SCHEMA rask_revocation FROM PUBLIC;
GRANT USAGE ON SCHEMA rask_revocation TO :"issuer";
CREATE OR REPLACE FUNCTION rask_revocation.end_sessions_of_dropped_roles() RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE ended integer;
BEGIN
  PERFORM pg_catalog.pg_stat_clear_snapshot();
  SELECT count(*) FILTER (WHERE pg_catalog.pg_terminate_backend(s.pid)) INTO ended
  FROM pg_catalog.pg_stat_activity AS s
  WHERE s.datname = pg_catalog.current_database()
    AND s.pid <> pg_catalog.pg_backend_pid()
    AND s.usesysid IS NOT NULL
    AND NOT EXISTS (SELECT FROM pg_catalog.pg_roles AS r WHERE r.oid = s.usesysid);
  RETURN ended;
END $fn$;
ALTER FUNCTION rask_revocation.end_sessions_of_dropped_roles() OWNER TO :"ender";
REVOKE ALL ON FUNCTION rask_revocation.end_sessions_of_dropped_roles() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION rask_revocation.end_sessions_of_dropped_roles() TO :"issuer";
