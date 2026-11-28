-- The catalog's database, its three base roles and the issuer, as the platform's DBA creates them (ADR 0230 §8,
-- docs/OPERATORS.md § 9). Run as the server's superuser on every install of the fixture, on an empty server and on one
-- that already holds them, so every statement converges: a role or the database is created only where missing, and each
-- role's attributes and password, the database's owner, its connect grants and the other databases' are set again on
-- every run.
--
-- Nobody logs in as a base role: every session is a credential the store's database engine issues, a login role of its
-- own that expires, made by the issuer as a member of one base role. The issuer may grant the base roles (ADMIN) but
-- neither acts as one nor inherits what one may do (INHERIT FALSE, SET FALSE), and it is a member of no role it creates
-- (`createrole_self_grant` unset), so its own login reaches no record. Ending a credential's sessions before its role is
-- dropped takes the right to signal another role's session, which `pg_signal_backend` grants (measured 2026-11-28 on
-- postgres 16.13 and OpenBao 2.2.0: with neither it nor a membership in the issued role the engine's revocation is
-- refused and the role and its session survive; with it, and no membership, the issuer is refused schema `rask` and
-- `SET ROLE`, and the revocation ends the session and drops the role).
--
-- psql variables (-v): migrator, catalog, maintenance, issuer (the role names), database (the catalog's database), and
-- issuer_password_file (the file holding the issuer's password).
\set ON_ERROR_STOP on
\set issuer_password `cat :'issuer_password_file'`

SELECT format('CREATE ROLE %I', role)
FROM unnest(ARRAY[:'migrator', :'catalog', :'maintenance', :'issuer']) AS role
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role) \gexec

-- No role but the server's superuser may create databases, only the migrator owns anything, and only the issuer creates roles.
ALTER ROLE :"migrator" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
ALTER ROLE :"catalog" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
ALTER ROLE :"maintenance" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
ALTER ROLE :"issuer" LOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'issuer_password';
ALTER ROLE :"issuer" RESET createrole_self_grant;
GRANT :"migrator", :"catalog", :"maintenance" TO :"issuer" WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;
GRANT pg_signal_backend TO :"issuer";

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
