# LH-614 (#863, 49677cf50): rask's expiring database credential compared with Lakekeeper and Polaris

I read the reference code from source at these commits on 2026-11-29:

- Lakekeeper `lakekeeper/lakekeeper` main @ `b31a79c4aabdb17ce2b55f8aebf10d3e7d5211c5` (paths below are under `crates/` unless they start with `docs/`)
- Lakekeeper chart `lakekeeper/lakekeeper-charts` main @ `732badae09566f2d1815a49ab8d7342d0dd1515b` (paths under `charts/lakekeeper/`)
- Polaris `apache/polaris` main @ `a0a1f1385238920d4cdc40b16673c1a657a9342d`

Every reference claim below was re-read at these commits. None is carried over from the older studies.
rask is read at HEAD `49677cf50`.

Abbreviations: `LK-pg` = `crates/lakekeeper-storage-postgres/src`, `LK-bin` = `crates/lakekeeper-bin/src`,
`LKC` = `charts/lakekeeper` in lakekeeper-charts, `PJ` =
`persistence/relational-jdbc/src/main/java/org/apache/polaris/persistence/relational/jdbc`, `PS` =
`site/content/in-dev/unreleased`, `db.py` = `packages/lakehouse/src/lakehouse/database.py`, `helpers` =
`chart/templates/_helpers.tpl`.

## Summary

| # | Point | rask (built) | Lakekeeper | Polaris | Verdict |
|---|---|---|---|---|---|
| 1 | Who issues, how long | The secret store's database engine issues a login role of its own per issue (`CREATE ROLE … VALID UNTIL … IN ROLE <base>`), lease 3600 s for the pools, the Job's 1800 s for the migration, never renewed | No issuer. A static user and password the operator supplies, living until someone changes it | A static user and password, or Quarkus's AWS RDS `credentials-provider` (IAM token per login), shipped in `runtime/common` | DIFFERS ON PURPOSE (zero trust: short-lived, scoped). rask is stricter than both |
| 2 | How it reaches the process | ESO `VaultDynamicSecret` → Secret → files at `/var/run/secrets/rask/database`; only paths and names in env. The migrator's is issued in memory and never in a Secret | `LAKEKEEPER__PG_PASSWORD` env from a Secret (or the chart's own config Secret holding the plain value) | `quarkus.datasource.password` env from a Secret, or none with the RDS provider | DIFFERS ON PURPOSE ("no secret through env"). rask is stricter |
| 3 | Renewal without restart; pool vs credential life | Files re-read at every new connection through one `..data`; `pool_recycle` 900 s + `pre_ping`; render refuses `recycle + refresh + 120 + deadline >= ttl` | Password read once into a `LazyLock` `CONFIG`; `max_lifetime` unset by default. A new password needs a restart | RDS provider: a token per new physical connection (Quarkus behaviour, not read). Static: restart | DIFFERS ON PURPOSE. rask is the only one that ties pool life to credential life by a render-time check |
| 4 | Early revocation | `DROP ROLE` then `rask_revocation.end_sessions_of_dropped_roles()`, at every revocation and every issue; the issuer holds no signal right | None in code; changing the password leaves sessions open | None in code | DIFFERS ON PURPOSE. rask is the only one with a revocation path |
| 5 | Migration's credential | Issued per migration as `rask_migrator`, held in memory, login revoked at the end (SIGTERM included); no Secret between releases | Same env, same ServiceAccount, same role as the server | The admin tool's bootstrap reads the same persistence Secret; one role with `CREATE` | DIFFERS ON PURPOSE (zero trust: no standing DDL login). rask is stricter |
| 6 | Server authentication the client insists on | `require_auth=scram-sha-256`; **no `sslmode`, so libpq's `prefer`**, no root CA, no knob, and the production guard does not cover this hop | `PG_SSL_MODE` (default `Prefer`) and `PG_SSL_ROOT_CERT` configurable; no SCRAM requirement | `sslmode` etc. through the JDBC URL or `additional-jdbc-properties`; docs show `sslmode=require` | **GAP, fixed in change 4**: every pod dials the platform's server `verify-full` by construction, against the image's trust store or `postgres.tls.ca` |
| 7 | Server-side bounds | Per session: `statement_timeout` 30 s, `idle_in_transaction_session_timeout` 300 s, keepalives 30/10/3 and `tcp_user_timeout` 60 s. Migration: `statement_timeout` = Job deadline, `lock_timeout` 10 s | Only the migration: `SET LOCAL statement_timeout` and `idle_in_transaction_session_timeout` 60 min. Docs ask the DBA for `idle_in_transaction_session_timeout` | None set | SAME intent, rask stricter (per session, in the code) |
| 8 | Signals before an outage | `database.credential.issued` + `.refresh` gauges, `DatabaseCredentialNotRenewed` (critical, ~25 min before lease end), `DatabaseCredentialUndated`; OTel pool metrics + `CatalogDatabasePoolExhausted`; readiness logs in afresh with the files' credential | Pool gauges, acquire-timeout counter, `/health` = `SELECT 1` on a pooled connection; no credential signal | Quarkus micrometer present; no datasource metrics enabled in the defaults; no credential signal | DIFFERS ON PURPOSE. rask is the only one that sees a stalled renewal |
| 9 | Per-service roles and grants | Three `NOLOGIN` base roles (migrator owns; catalog and maintenance get per-table grants from each revision), the issuer (`CREATEROLE`, `ADMIN` without `INHERIT`/`SET`), the ender (`pg_signal_backend`); PUBLIC's `CONNECT` revoked elsewhere | One role owns, migrates and serves | One datasource role with `USAGE` and, for bootstrap, `CREATE` | DIFFERS ON PURPOSE (least privilege, ADR 0230 §8-9). rask is stricter |

## Per point

### 1. Who issues the credential, and how long it lives

- **rask.**
  - The engine's statements are `chart/files/database-credential.json:2-9`: `CREATE ROLE "{{name}}" LOGIN PASSWORD '{{password}}' VALID UNTIL '{{expiration}}' IN ROLE {{base}}`, then the session-ending call. Revocation is `DROP ROLE IF EXISTS` and the same call.
  - `helpers:166-183` (`lance.databaseCredentials`) renders one engine role per consumer (`<release>-catalog`, `-maintenance`, `-migrator`) with `default_ttl` = `max_ttl` = the lease. `lance.databaseLeaseSeconds` (`helpers:132-135`) is `postgres.catalog.credentials.ttlSeconds` (3600, `chart/values.yaml:1770`) for a `files` consumer and the bootstrap Job deadline (1800, `helpers:1162`) for the migrator.
  - Each consumer's store role is bound to its own ServiceAccount, and its token lives as long as the lease (`chart/templates/secret-store-identities.yaml:20-26`), because the store revokes a lease when the token that read it expires (ADR 0230 §8, D3).
  - The issuer is the only role with a password (`deploy/fixtures/postgres/chart/files/provision.sql:30-38`). `docs/OPERATORS.md` § 9 has the store operator run `rotate-root` so only the store knows it.
- **Lakekeeper.** No issuer. `LK-pg/config.rs:22-23` holds `pg_user`/`pg_password` as plain options. The chart passes a user and password from `externalDatabase.userSecret`/`passwordSecret` or from plain values (`LKC/values.yaml:633-653`). Nothing in the code expires or renews them.
- **Polaris.** The default is a static `quarkus.datasource.username`/`password` (`PS/metastores/relational-jdbc.md:42-61`). The alternative is Quarkus's AWS RDS credentials provider, an IAM token per login (`relational-jdbc.md:63-79`). Its extension ships in the server: `runtime/common/build.gradle.kts:28-29` (`io.quarkiverse.amazonservices:quarkus-amazon-rds`). No Vault provider: code search for `quarkus-vault` in the repository finds nothing.
- **Verdict.** DIFFERS ON PURPOSE. Zero trust asks for "every credential scoped and short-lived". Polaris's RDS path is the closest, but it is AWS-only. rask's engine works with any Postgres and also gives each issue a role of its own, which can be revoked.

### 2. How it reaches the process

- **rask.**
  - `chart/templates/external-secrets.yaml:83-131`: per `files` consumer, a `VaultDynamicSecret` generator logs in as the consumer's own ServiceAccount (`:101-107`) and reads `<mount>/creds/<engine role>`. An ExternalSecret with `refreshInterval` = `refreshSeconds` (`:115`) writes `username`, `password` and `issued_at: {{ now | unixEpoch }}` (`:121-124`).
  - `helpers:185-194` mounts the Secret read-only at `/var/run/secrets/rask/database`, mode 0440. `helpers:145-160` (`lance.databaseEnv`) puts only the host, port, database name, directory or mount, engine role, refresh and base role in env. No secret is in env.
  - The migrator (`delivery: process`, `helpers:126-130`) gets the mount and engine role in env. `services/catalog/src/catalog/core/schema.py:334-360` logs in to the store and calls `issue_database_credential` (`packages/lakehouse/src/lakehouse/governed/secrets.py:476-495`), then holds the answer in memory (`db.py:197-203`).
- **Lakekeeper.** `LKC/templates/_helpers.tpl:197-221` sets `LAKEKEEPER__PG_PASSWORD` from a `secretKeyRef`. Without `passwordSecret`, the chart writes the plain value into its own `-config-envs` Secret, which is loaded as env (`LKC/templates/config/secret-config-envs.yaml:35-38`). `LK-pg/config.rs:210-227` reads it from env through figment.
- **Polaris.** `helm/polaris/templates/_helpers.tpl:240-261` (`polaris.secretToEnv`, `polaris.persistenceEnv`) maps the persistence Secret's `username`, `password` and `jdbcUrl` to env `quarkus.datasource.*`.
- **Verdict.** DIFFERS ON PURPOSE. "No secret through env" is one of the four facts. Both references put the database password in env.

### 3. Renewal without a restart, and the pool's life against the credential's

- **rask.**
  - `db.py:157-194`: each new connection resolves `..data` once and reads both files from that one version. A kubelet swap therefore cannot pair one credential's name with the next one's password.
  - `db.py:559-575`: `async_creator` calls `credential_files` at each connect, with `pool_recycle` = `RASK_DATABASE_RECYCLE_SECONDS` (900 s, `chart/values.yaml:1781`), `pool_pre_ping=True` and `max_overflow=0`.
  - `helpers:171-172` refuses a render where `recycleSeconds + refreshSeconds + 120 + catalog.requestDeadlineSeconds >= ttlSeconds`. At the defaults that is 900 + 900 + 120 + 300 = 2220 < 3600.
  - The live test `services/catalog/tests/test_the_catalogs_database_credential_is_renewed_without_a_restart.py` exists (I did not run it).
- **Lakekeeper.**
  - `LK-pg/config.rs:11` `pub static CONFIG: LazyLock<DynAppConfig>` is read once. `LK-pg/lib.rs:334-366` (`build_connect_ops`) copies `CONFIG.pg_password` into `PgConnectOptions` when the pool is made (`get_reader_pool`/`get_writer_pool`, `lib.rs:69-85`, called once in `LK-bin/serve.rs:151-160`).
  - `lib.rs:314-326` sets `max_lifetime` only if `pg_connection_max_lifetime` is given (default `None`, `config.rs:55`), and `test_before_acquire` defaults to false (`config.rs:54`).
  - A rotated password therefore reaches no connection until the process restarts.
- **Polaris.** No pool or credential code of its own: the datasource is Quarkus Agroal (`PS/metastores/relational-jdbc.md:25-26`). With the RDS provider, the IAM token is fetched by Quarkus when a connection is made. That is Quarkus's code, which I did not read (see "Not confirmed"). With a static password, a change means a restart.
- **Verdict.** DIFFERS ON PURPOSE. Neither reference bounds a connection's life by its credential, because neither has a credential that ends. Polaris's RDS token is checked only at login, as Postgres's `VALID UNTIL` is. rask needs the recycle bound because its revocation also ends the sessions (point 4).

### 4. Early revocation: what ends the sessions of a revoked credential

- **rask.**
  - `provision.sql:55-78`: `rask_revocation.end_sessions_of_dropped_roles()` is `SECURITY DEFINER`, has `search_path` pinned, is owned by the ender (the only holder of `pg_signal_backend`, `:35-38`), and is executable by the issuer alone (`:77-78`).
  - It clears the stats snapshot (`:67`), then terminates every backend on the catalog's database whose `usesysid` no longer names a role (`:68-73`).
  - The engine calls it after the drop at every revocation, and at every issue (`database-credential.json:4,8`). That covers the window where a login lands between `DROP ROLE` and its commit (`provision.sql:15-18`).
  - The operator's early revoke is `bao lease revoke -prefix database/creds/<release>-catalog`, then ESO `force-sync` (`docs/OPERATORS.md` § 9).
- **Lakekeeper.** Nothing in `LK-pg` ends sessions. Grep of `lib.rs`, `dbutils.rs` and `config.rs` for `pg_terminate_backend` finds only test code (`lib.rs:547-565`, which stages a lost connection). Revoking means changing the password and restarting.
- **Polaris.** Nothing in `PJ` ends sessions (grep of `DatasourceOperations.java` for `terminate`: none).
- **Verdict.** DIFFERS ON PURPOSE. Only rask can end a credential before its natural end, and it does so without giving the issuer a general signal right.

### 5. The migration's credential, and its separation from the serving role

- **rask.**
  - `schema.py:310-331` (`migrate`) connects through `_migrators_credential` (`:334-360`). It logs in to the store, is issued a credential at `<mount>/creds/<release>-migrator`, holds it in memory, and calls `revoke_own_login` in `finally` (`secrets.py:497-533`, `auth/token/revoke-self`). Revoking the login ends the lease.
  - The migrator's policy is the only one that adds `revoke-self` (`secret-store-identities.yaml:23`).
  - `services/catalog/src/catalog/schema.py:54-63` turns SIGTERM into a task cancel, so the same `finally` runs (`:7-9`).
  - The Job acts as `rask_migrator` (`-c role=`, `db.py:533-536`). It is a separate ServiceAccount, `<release>-sa-catalog-migrate` (`helpers:126-130`). Serving pods act as `rask_catalog` and `rask_maintenance`, which own nothing.
  - `schema.py:293-307`: advisory lock first, then `SET LOCAL lock_timeout` (10 s, `:106`).
- **Lakekeeper.** `LK-bin/main.rs:432-450` (`migrate`) builds a writer pool from the same `CONFIG`, and therefore the same user, as `serve`. The chart's migration Job uses the same env (`LKC/templates/db-migration.yaml:77-80`) and the same ServiceAccount (`:64`) as the catalog.
- **Polaris.** Bootstrap is the admin tool on the same datasource configuration (`runtime/admin/src/main/resources/application.properties:34-75`). The chart guide runs it with the `polaris-persistence` Secret's username and password (`PS/helm-chart/production.md:170-180`). The role needs `USAGE` and, for bootstrap, `CREATE` on the schema (`PS/metastores/relational-jdbc.md:170-176`).
- **Verdict.** DIFFERS ON PURPOSE. rask keeps no standing DDL login: it exists only while a migration runs. Both references run DDL and DML as one long-lived role.

### 6. Server authentication the client insists on

- **rask.**
  - `db.py:511-538` (`_connect`) passes `require_auth="scram-sha-256"` (`:521`). The client refuses a server that asks for a clear password or none.
  - It passes **no `sslmode`, `sslrootcert` or `channel_binding`**, so libpq's default `prefer` applies: TLS if the server offers it, with no certificate check, and plaintext otherwise.
  - Grep of `packages`, `services` and `chart` for `sslmode`/`PGSSL`/`sslrootcert` finds only the store-engine and OpenFGA URIs with `sslmode=disable` (`chart/templates/openbao-seed.yaml:500`, `external-secrets.yaml:156`).
  - `chart/templates/prod-credentials.yaml` refuses plaintext on every hop that leaves the release (ADR 0220's context), but has no Postgres entry beyond refusing the development server (`:13-14`). ADR 0220 covers pod-to-pod inside the release, not the platform's Postgres.
  - `docs/OPERATORS.md` § 9 shows `sslmode=verify-full` for the store engine's own connection, but not for rask's pods.
- **Lakekeeper.** `LK-pg/config.rs:28-29` (`pg_ssl_mode`, `pg_ssl_root_cert`), `:63-100`: all six libpq modes. `lib.rs:366-370`: `.ssl_mode(CONFIG.pg_ssl_mode.unwrap_or(PgSslMode::Prefer))` and `.ssl_root_cert(cert)`. Documented at `docs/docs/configuration.md:76-77`. No SCRAM requirement.
- **Polaris.** No TLS code. TLS is pgjdbc's, set in the JDBC URL or `quarkus.datasource.jdbc.additional-jdbc-properties.*`. The RDS example sets `ssl=true`, `sslmode=require` (`PS/metastores/relational-jdbc.md:71-72`).
- **Verdict.** **GAP, fixed in change 4.** SCRAM keeps the password itself off the wire, but without channel binding it does not stop an active relay. With `prefer`, a session's governance records crossed the network in clear, and the server was never verified. Both references let an operator require verified TLS; rask now requires it of the platform's server with no way to weaken it. See "The gap, and its fix".

### 7. Server-side bounds

- **rask.**
  - `db.py:533-536` sends `-c statement_timeout=…s -c idle_in_transaction_session_timeout=…s` as startup options on every connection (30 s and 300 s, `chart/values.yaml:1783-1785`, env at `chart/templates/services.yaml:99-100` and `maintenance.yaml:94-95`).
  - `db.py:526-530` sets keepalives (idle 30 s, interval 10 s, count 3) and `tcp_user_timeout` 60 000 ms.
  - The migration sets `statement_timeout` to the Job deadline (`chart/templates/catalog-migrate.yaml:40`) and `lock_timeout` 10 s after the advisory lock (`schema.py:300-302`).
  - A cancel (57014) answers 503 (`db.py:224-226`, `:262`).
- **Lakekeeper.**
  - Only the migration bounds itself: `LK-pg/migrations/mod.rs:396-405`, `SET LOCAL statement_timeout = '60min'` and `idle_in_transaction_session_timeout = '60min'`.
  - The serving pools set none (grep of `lib.rs`, `serve.rs`, `main.rs`: no `statement_timeout`, `keepalive` or `lock_timeout`).
  - `docs/docs/production.md:15` asks the operator to set `idle_in_transaction_session_timeout` on the database.
- **Polaris.** None set (grep of `DatasourceOperations.java`, `RelationalJdbcConfiguration.java` and `application.properties`). It only classifies a 57014 or a timeout after the fact (`PJ/DatasourceOperations.java:75-82`).
- **Verdict.** SAME intent as Lakekeeper's production advice. rask sets the bounds per session in code, so they travel with the component ("a fix must travel with the code").

### 8. What signals a credential or renewal problem before it becomes an outage

- **rask.**
  - `db.py:319-334` and `:360-377` export `database.credential.issued` (from the `issued_at` file ESO stamps) and `database.credential.refresh`.
  - `deploy/alerting/rules.yml:763-779` `DatabaseCredentialNotRenewed`: the oldest replica's credential is older than 2 × refresh for 5 min, critical, about 25 min before lease end at the defaults. `:784-798` `DatabaseCredentialUndated`: no stamp for 15 min, warning.
  - Pool metrics (`db.client.connection.count/max/wait_time/timeouts`, `db.py:346-393`), with the timeout series started at 0 (`db.py:586-587`), feed `CatalogDatabasePoolExhausted` (`rules.yml:739-752`).
  - Readiness opens a fresh login with the files' current credential (`db.py:540-556`), so a refused credential shows even while pooled connections still work. It is reported, not gating (ADR 0230 §12).
- **Lakekeeper.** Pool gauges and an acquire-timeout counter (`LK-pg/pool_metrics.rs:12-35`, sampled every 15 s; `lib.rs:252`). `/health` runs `SELECT 1` through the pool (`lib.rs:193-201`), which reuses an open connection and would not reveal a refused new login. No credential metric, and no alert rules in the repository read.
- **Polaris.** `quarkus-micrometer` with Prometheus is on (`runtime/service/build.gradle.kts:73-74`, `application.properties:46-47`), but `quarkus.datasource.metrics.enabled` appears in neither `application.properties`. No credential signal.
- **Verdict.** DIFFERS ON PURPOSE. Only rask has a credential that can stop being renewed, and it pages on the age the pod sees, which covers ESO, the store and the kubelet in one signal.

### 9. Per-service roles and their grants

- **rask.**
  - `provision.sql:25-53`: `rask_migrator`, `rask_catalog` and `rask_maintenance` are `NOLOGIN` with no password. The migrator owns the database.
  - The issuer has `LOGIN CREATEROLE`, `ADMIN` on the three without `INHERIT` or `SET`, `createrole_self_grant` reset, and no `pg_signal_backend`. The ender is `NOLOGIN` and holds `pg_signal_backend`.
  - `REVOKE ALL ON DATABASE … FROM PUBLIC`. `CONNECT` is granted to catalog, maintenance and issuer. PUBLIC's `CONNECT` is revoked on every other database (`:51-53`).
  - Table grants live in each revision through `grant()` (`schema.py:148-159`): `r0001_principals.py:36-38`, `r0002_roles.py:34`, `r0003_contracts.py:34`, `r0004_maintenance_policies.py:40-41`, `r0005_registries.py:80-84`. Maintenance gets only `SELECT`.
- **Lakekeeper.** One `externalDatabase.user` (`LKC/values.yaml:633-641`) creates, migrates and serves. The only `GRANT`s in `LK-pg/migrations/mod.rs` are in tests (`:960-993` sets up an app role that owns its schema), so the tables belong to the migrating user.
- **Polaris.** One datasource user. The DBA creates the schema, and that user needs `USAGE` plus `CREATE` for bootstrap (`PS/metastores/relational-jdbc.md:170-176`).
- **Verdict.** DIFFERS ON PURPOSE (least privilege, ADR 0230 §8-9). Neither reference separates DDL from DML, or one service from another.

## The gap, and its fix

**GAP 1 (point 6): rask could not require verified TLS to the platform's Postgres.** Fixed in change 4 (below).

- What is wrong: `db.py:511-538` sets no `sslmode`, so every catalog, maintenance, readiness and migration session uses libpq's `prefer`, with no knob in `DatabaseAddress` (`db.py:102-121`) or the chart, and `prod-credentials.yaml` does not refuse it.
- Why it is worse than the references, against zero trust: the Postgres hop leaves the release (the platform's server, `postgres.externalHost`), the same class of hop ADR 0220's context says the render already refuses in plaintext for OpenFGA, S3, OTLP, the store and the bus. Lakekeeper exposes `PG_SSL_MODE` and `PG_SSL_ROOT_CERT` (`LK-pg/lib.rs:366-370`), and Polaris takes them in the JDBC URL. SCRAM without channel binding protects the password, not the session.
- What rask should do:
  - Add `RASK_DATABASE_SSLMODE` (default `verify-full`) and `RASK_DATABASE_SSLROOTCERT`, passed in `_connect`.
  - Add `channel_binding=require` once TLS is on, so SCRAM is bound to the TLS channel.
  - Chart values `postgres.tls.mode` and `postgres.tls.ca` (a ConfigMap, as `openbao.ca` is), rendered for the catalog, maintenance and the migration Job.
  - `prod-credentials.yaml` refuses a mode below `verify-full` on a real deployment. The development fixture may keep `disable` behind `postgres.enabled`.
  - It is app and pod-spec work, GitOps-declared, and meets all four facts.

**How change 4 closes it, and where it departs from the suggestion above.**

- `DatabaseAddress` takes `RASK_DATABASE_SSLMODE` (`verify-full` by default, or `disable`, no mode between them) and `RASK_DATABASE_SSLROOTCERT` (a file that exists at boot, or `system` for the image's trust store); `_connect` passes the root only under `verify-full`, since libpq 18 refuses `sslrootcert=system` with a weaker mode (measured).
- `system` is libpq's word for OpenSSL's default trust paths, and psycopg-binary bundles an OpenSSL built with `OPENSSLDIR: "/usr/lib/psycopg-openssl"`, which no image holds: measured on libpq 18.0.6, `system` refused a server signed by a root in reach until `SSL_CERT_FILE` named it. The image therefore sets `SSL_CERT_FILE` to its own `ca-certificates` bundle (`.docker/rest-catalog.dockerfile`), found by the change's review round.
- The same rule reaches the hops the comparison's grep found with `sslmode=disable`: OpenFGA's datastore URI (when the chart runs OpenFGA) and the development store's engine connection follow `lance.postgresSslMode` too, verified against their images' trust stores; a private CA is refused beside them, since neither can mount it.
- The chart derives the mode from where the database is (`lance.databaseEnv`): the development fixture `disable`, the platform's server `verify-full`. There is no `postgres.tls.mode` value, so nothing can weaken it, and a real deployment already refuses the fixture, so no new refusal is needed. `postgres.tls.ca` (a ConfigMap and key, as `openbao.ca`) names a private CA, mounted into every pod that dials (`lance.databaseCa`) and refused beside the fixture.
- No `channel_binding=require`: OPERATORS § 9 admits a session-mode pooler, which terminates TLS and could not bind SCRAM to the client's channel, and `verify-full` already authenticates the server; libpq's default still binds when the server offers SCRAM-SHA-256-PLUS.
- The suite's Postgres now serves TLS under a CA minted for the run, so every database test dials `verify-full`; `packages/lakehouse/tests/test_a_pool_reaches_its_database_only_over_tls_it_verifies.py` holds that a pool's sessions are encrypted and that a server its root does not sign is refused.

There is no other GAP. Every other difference is on purpose (zero trust or least privilege), and rask is stricter on it than both references.

## Notes on accepted differences (no action)

- **ESO's double issuance** (`docs/OPERATORS.md` § 9; ADR 0230 §8 amendment, change 3) has no counterpart in either reference, since neither issues credentials. It is accepted and documented: a consumer holds at most twice the expected live credentials.
- **A refused login reads as an outage (503).** Neither reference distinguishes an authentication failure from an outage either (Lakekeeper maps a pool error to 500 `DatabaseError`, `LK-pg/dbutils.rs:46-72`). rask's readiness and `DatabaseCredentialNotRenewed` cover the distinction operationally.
- **Lakekeeper's readiness gates** (`docs/docs/production.md:27`: `/health` 503 drives the probes). rask's is reported, not gating, on purpose (ADR 0230 §12).

## Not confirmed

- **Quarkus Agroal's credentials-provider timing**: whether Polaris's RDS provider is called at every new physical connection. That is Quarkus or quarkiverse code, which I did not read. I looked only at `PS/metastores/relational-jdbc.md:63-84` and `runtime/common/build.gradle.kts:27-29`.
- **Agroal's default `max-lifetime` and Quarkus's default `quarkus.datasource.metrics.enabled`**: not set in Polaris's `application.properties` (runtime/defaults and runtime/admin), so they are Quarkus defaults I did not read.
- **pgjdbc's default `sslmode` (`prefer`) and `tcpKeepAlive` (false)** as they apply to Polaris: from memory of pgjdbc, not read.
- **Whether sqlx can set TCP keepalives on `PgConnectOptions`**: grep of Lakekeeper finds no keepalive setting. I did not read sqlx.
- **Lakekeeper alert rules**: I found none in the two repositories' paths I read (`LK-pg`, `LK-bin`, `LKC/templates`). I did not search the whole Lakekeeper tree for Prometheus rules.
- **libpq's `prefer` behaviour in psycopg-binary's bundled libpq** (TLS opportunistic, no verification): this is libpq's documented default. I did not measure it against the development server, and I did not check whether that server offers TLS.
- **rask's live test** `services/catalog/tests/test_the_catalogs_database_credential_is_renewed_without_a_restart.py`: I confirmed it exists, but I did not read or run it.
- **The two prior studies** (`lakekeeper-postgres-study.md`, `polaris-gravitino-unity.md`): I did not use them. Every reference claim here was read at the commits above.
