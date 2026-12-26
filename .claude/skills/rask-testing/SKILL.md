---
name: rask-testing
description: "rask's pytest wiring, its real-collaborator fixtures, and the row rule for how many tests a change may add: the globbed testpaths, importlib mode, the e2e markers, which lane runs what (make test, check-fast, dagger call test, the e2e-stack lane), what the root conftest already does, and what stands in for Lance, S3, NATS, OpenFGA and a service app. Use when writing, changing, deleting or auditing any test in rask, when a new tests/ directory runs in no lane, or when a test needs a real collaborator."
---

# rask × pytest — wiring, fixtures, and the row rule

Load the generic skills first. This one repeats none of them:

- `writing-python` → `references/testing.md`: what a test is for, tiers (integration tests are the
  keepers), red, what is not a test, doubles, async, parametrize.
- `testing-python`: the suite as a whole, including the red-check recipe and pruning.
- `fastapi` → `references/testing.md`: the client that runs the lifespan, an app built at import,
  `dependency_overrides`.

What follows is only what is true of rask.

## The row rule

A change works a row — a GitHub issue of this repository, title `LH-243: …` (`docs/agents/issue-tracker.md`) — and each row states what it
*Closes when:*.

1. **Find the test that already drives the seam.** Test files are named per claim, not per module, so
   a file name will not lead you there. Search by symbol or route:
   `git grep -l '<symbol>' -- 'packages/*/tests/*' 'services/*/tests/*' tests`. A
   wildcard pathspec must match the whole path, so `'packages/*/tests'` matches nothing.
2. **At most one test per closes-when clause**, and it replaces the test of the same seam rather than
   sitting beside it.
3. **Red check** (`testing-python` § The red check), with `<src-root>` = `<member>/src` and the scope
   `<member>/tests tests/integration <the directories step 1 found> -m "not e2e" -n 16`.
4. **State the net test delta in the commit message**: `tests: +N −M`.
5. **Per-test coverage runs under `COVERAGE_CORE=pytrace`.** On Python 3.15 coverage 7.15.2 has no C tracer and
   defaults to its `sys.monitoring` core, which records a line only for the FIRST test that runs it: measured
   2026-12-05, a test that runs 42 production lines showed 3 beside the other tests of its file, and the whole suite
   left 1,657 tests with no run context of their own where the pure-Python tracer leaves 416 (320 of them chart render
   tests). The union of executed lines is right under either core; the zero-line and subset-twin finders
   (`testing-python` → `references/pruning.md`) are right only under `pytrace`. The suite runs about 1.7× as long
   under it, and a timing-sensitive test can fail there and pass alone.

Done when: each closes-when clause names the one test that pins it, that test was red with the fix
reverted, and the commit message carries the delta.

## Where a test goes

| The claim needs                                   | Directory                                                                                       |
| ------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| One member's code, through its app or public API  | `packages/<m>/tests`, `services/<m>/tests`, so deleting a member deletes its tests and `make test` stays green (XC-183) |
| Several members in one flow, or a fixture from `tests/integration/conftest.py` (`real_ns_client`) | `tests/integration`: a conftest's fixtures reach only the tests beneath it |
| The rendered chart, or a fixture's render         | `tests/chart`, through `tests/chart/chart_render.py` (`render_fixture` for `deploy/fixtures/<name>`) |
| A deployed stack                                  | `tests/e2e-py`, run by the e2e-stack lane unless it carries a marker the lane leaves out: § Wiring |

## Wiring

Read `[tool.pytest.ini_options]` in the root `pyproject.toml` for the current values. These are the
consequences it does not spell out.

- **`testpaths` is globbed.** `packages/*/tests` and `services/*/tests` enrol a new member's `tests/`
  the moment it exists; only a new top-level `tests/<x>/` needs adding by hand. Coverage's
  `source = ["services", "packages"]` with `[tool.coverage.report] include_namespace_packages` counts
  every member's `src` in the denominator with no edit.
- **The e2e-stack lane runs every `tests/e2e-py` module it can serve** (ADR 0167). Every offline lane
  deselects `e2e`; the lane's first session selects by the markers a module does NOT carry (`phase1`,
  `nats_auth`, `rustfs_provisioning`, `edge`, `cleanup`, each with its reason in
  `scripts/e2e_stack.sh`; the lane runs the observability fixture, whose Collector every service exports to as itself, so the
  `observability` suite runs in it, ADR 0214, ADR 0215), under `--require-live`, so a new module runs on push the day it lands and one
  the lane cannot serve fails the lane. A module that needs what the lane does not stand up gets a
  per-suite marker registered in the root `pyproject.toml` with a `make e2e-<suite>` target (listed in
  `E2E_SUITES`), the lane's exclusion with its reason, and either the lane that runs it (`ci.yml`, a
  `.dagger/*.go` lane) or, in its marker's description, `runs in no CI lane:` and why
  (`scripts/every_e2e_suite_runs_in_a_lane.py`, in `make lint`, collects each lane as it runs and refuses a marker no
  lane selects without one). A `make e2e-<suite>` target alone is not CI. `tests/unit/test_e2e_collection_gate.py` checks only that
  `tests/e2e-py` collects without an error and what a live drive selects from it.
  A change that deletes a suite deletes its marker, its target, its `E2E_SUITES` entry and every
  script line that names it: pytest exits 4 on a path that does not exist and 5 on a marker no test
  carries, and either kills the lane.
- **Phase 1's acceptance reads one drive.** A `phase1` module (one per criterion, XC-090) asserts on the
  bring-your-own scenario `tests/e2e-py/byo_scenario.py` drives once per session (`conftest.py`'s `byo_tenant`
  and `byo_run`), so a session running several modules reads one tenant and one run; add what a new criterion
  needs to `ScenarioRun` rather than driving again. A criterion whose claim is about the catalog's doors rather
  than the run (criterion 2's principal × door matrix, `test_the_catalog_is_correct.py`) makes its own objects in
  the shared tenant's warehouse, under names that do not carry the project id, so the other criteria read only what
  the scenario made. The bus is read through `tests/e2e-py/bus.py`, by sequence, with no consumer of its own.
  What every criterion reads to call the estate correct (each ref's history, the commit feed's events about the drive and
  each table's uuid) is `tests/e2e-py/correctness.py`, so a new criterion holds the
  estate to the same readings. The acceptance is the marker, not a file list: `make e2e-phase1` and the e2e-stack
  lane run `-m phase1`, so a module joins both by carrying it; the scenario's own module
  (`test_a_bring_your_own_pipeline_runs_end_to_end.py`) carries it beside `byo_pipeline`.
- **The soak reads a kept drive five minutes later.** A run passed `--keep-drive PATH` keeps the scenario's tenant when every
  test it ran passed, and records the drive at PATH (`tests/e2e-py/kept_drive.py`); a run passed `--soak PATH`
  resumes it, runs `test_the_estate_stays_correct_while_it_runs.py` (marker `soak`, deselected without `--soak`)
  once `LANCE_E2E_SOAK_SECONDS` (300 by default) have passed, and removes the tenant when it passes. The e2e-stack lane soaks
  at once (`LANCE_E2E_SOAK_SECONDS=0`) so keeping and resuming run on every push; the deployed estate soaks its five minutes
  through `bash scripts/e2e_live.sh -m soak --require-live --soak PATH` or `make e2e-soak`.
- **A chaos drill runs only when the run asks for it.** A test marked `chaos` takes a dependency of the release
  down, so `tests/e2e-py/conftest.py` deselects it unless the run passes `--chaos`: a plain live drive, `-m phase1`
  included, runs none, and a run that asks for them runs them after every other test it selected
  (`tests/unit/test_e2e_collection_gate.py`). Criterion 5's drills (`test_the_estate_is_resilient.py`, XC-095)
  carry both `phase1` and `chaos`; the e2e-stack lane runs them with `--chaos`, and the deployed release only through
  an explicit `bash scripts/e2e_live.sh -m phase1 --require-live --chaos` or `make e2e-chaos`. A drill acts through
  `tests/e2e-py/chaos.py`, which takes each dependency down without destroying what it holds, and restores it in a
  `finally`.
- **`--import-mode=importlib`.** The `from test_invariants import ...` lines in `tests/chart` resolve
  only because `tests/chart/conftest.py` inserts that directory into `sys.path`; don't copy them. A
  shared helper goes in a plain module, as `tests/chart/chart_render.py` does (`writing-python` →
  `references/testing.md` § Fixtures).
- **Markers.** `e2e` means a live stack: `tests/e2e-py/conftest.py` applies it to everything collected there, and each
  per-suite selector (`cas`, `nats_auth`, ...) rides on top of it; `make test` and CI deselect it. `strict_markers = true`
  ([[XC-202]]), so a marker the root `pyproject.toml` does not register fails collection: register a new one there.
- **An empty parametrize is a collection error.** `empty_parameter_set_mark = "fail_at_collect"`, so a test whose
  cases come off a walk (the routes, the rendered chart) fails collection when the walk finds nothing, instead of
  skipping and asserting nothing. Walk a FastAPI app's routes with `services/catalog/tests/router_walk.py`'s
  `mounted()`: `router.routes` holds included routers as opaque wrappers in this FastAPI.
- **Async is strict.** No `asyncio_mode` is set, so pytest-asyncio runs in strict mode. The `anyio`
  plugin is loaded too; most async tests use `@pytest.mark.asyncio`, so write new ones that way.
- **Code-shape rules live in ruff and import-linter.** A banned name is a `TID251` entry in the root
  `[tool.ruff.lint.flake8-tidy-imports.banned-api]`, and a ban for test code in `tests/ruff.toml`, which every test
  root's `ruff.toml` extends and which replaces the production bans there (`types.SimpleNamespace`, and
  `pyarrow.proxy_memory_pool` outside `tests/measured_pools.py`); the root table carries those two as well, for the root
  `conftest.py`, which no test root's config judges. A sanctioned use takes a line-level
  `# noqa: TID251`, and only a module that IS the seam takes a per-file ignore. A layer rule is a
  contract in `.importlinter` (the lakehouse's, in which no client is a root package: each is forbidden as an external
  name) or, for a member, in its own
  `pyproject.toml` `[tool.importlinter]`; `make lint-imports`
  (part of `make check`) runs `.importlinter`, then every member pyproject that declares `[tool.importlinter]`, found by
  grep, so it names no client and holds with every client tree deleted.

### Lanes

| Lane                                              | What it runs                                                                                                      |
| ------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `make test`                                       | (`make test`, `check-fast` and `coverage` first export `.localbin/openfga`, `.localbin/postgres` and `.localbin/bao` through Dagger, `make openfga`, `make postgres` and `make openbao`) `-m "not e2e"` at `-n 16` (`PYTEST_WORKERS=0` for one process) |
| `make check-fast`                                 | `tests/unit tests/chart tests/integration` at `-n 16`, with no marker filter. `--dist loadfile`, because three suites are parallel-unsafe at the file level (the `lance.audit` process-global logger, `configure_audit`'s level, the registry CAS markers) |
| `make coverage`                                   | `-m "not e2e" --cov`, on request only                                                                             |
| CI: `dagger call test` (`.dagger/test.go`)        | the `make test` marker filter without `tests/chart`, at `-n 4`, with `--timeout=300 --timeout-method=thread`, helm, the OpenFGA binary and the Postgres install (`.dagger/postgres.go`, at `.localbin/postgres` under the source) in place |
| CI: `dagger call chart-tests` (`.dagger/test.go`, ms-gates leg `chart-tests`) | `tests/chart`, the chart's render tests, in the same container ([[XC-172]]), with the Postgres install and the openbao fixture's pinned `bao` on PATH, against which the store fixture's client converge runs (XC-230) |
| CI: `dagger call governance-chain` | a real Dex, OpenFGA and catalog as Dagger services on RustFS, asserting through `tests/e2e-py/test_governance_e2e.py` under `--require-live` (the e2e-stack lane runs the same module on the chart's render). The catalog holds no store key, as the chart's does not: it exchanges a ServiceAccount token a stand-in issuer signs (`scripts/lane_store_issuer.py`, `.dagger/store_identity.go`) at the store's STS for the canned policy the chart renders for it ([[XC-081]]) |
| CI: `dagger call rustfs-lifecycle`, `dagger call smoke-rustfs` | `tests/e2e-py/test_e2e.py` under `--require-live` against a catalog whose bytes are on RustFS, booted on the exchanged session as governance-chain's is, and `scripts/smoke_rustfs.py` through `lakehouse.storage` |
| CI: `dagger call rustfs-provisioning` (= `make rustfs-provisioning`) | `tests/e2e-py/test_a_policy_the_store_refuses_fails_the_provisioning_hook.py`, `tests/e2e-py/test_a_reclaim_session_deletes_one_tables_bytes_and_nothing_else.py`, `tests/e2e-py/test_the_storage_probe_finds_rustfs_refusing_a_writer_the_final_manifest.py` (the warehouse storage probe under sessions the catalog's own policies narrow, [[LH-511]]), `tests/e2e-py/test_a_writers_session_rewrites_a_table_holding_external_blob_pointers.py` (a compaction's rewrite under a write-tier session, which is refused the external objects its blob pointers name, [[LH-410]]) and `tests/e2e-py/test_a_bucket_at_its_quota_refuses_a_write_in_words_the_lakehouse_reads.py` (a hard quota on a bucket, and the store's refusal of a write past it read as a full store, ADR 0234) and `tests/e2e-py/test_the_store_answers_maintenance_which_buckets_send_store_events.py` and `tests/e2e-py/test_the_catalog_takes_only_a_bucket_marked_for_its_warehouse.py` (the warehouse's bucket mark read and written under the catalog's rendered canned policy, [[LH-633]]) and `tests/e2e-py/test_maintenance_s3_e2e.py`, which makes and removes buckets no identity on the shared estate may (marker `rustfs_provisioning`) under `--require-live`: the provisioning hook's `scripts/rustfs_admin.py`, the purge under a reclaim session's policy, and the hourly audit's read of each bucket's event configuration under maintenance's rendered canned policy, against a throwaway RustFS booted as the fixture boots it (root pair from files, a NATS notify target, helm for the render, and the Postgres install at `.localbin/postgres`, since maintenance's pass reads its policy from the catalog's database; `tests/e2e-py/throwaway_rustfs.py`, fixture `rustfs_store` in `tests/e2e-py/conftest.py`); the e2e-stack lane leaves the marker out, since it provisions IAM on the store it runs against |
| CI: `dagger call nats-auth` (= `make nats-auth`, ms-gates leg `nats-auth`) | `tests/e2e-py/test_nats_admits_each_client_only_to_its_own_subjects.py` (marker `nats_auth`) under `--require-live`: the NATS fixture's three nats-servers clustered in operator mode with TLS on the client port (a CA of the run's own) and the AUTH account's sentinel as `default_sentinel`, each stream at the chart's default replicas as on the estate, with test-only nsc keys (`tests/e2e-py/nats_auth_rig.py`, `Rig`): the permission table read off the render (`bus_users`: the lakehouse's own users are session users, each with a scoped signing key on APP whose scope is its row; every other row a static nsc user), two real `bus-signer` processes (built from `.docker/bus-signer.dockerfile`'s `build` stage) on the callout, and a TokenReview the rig answers from the tokens it issues per ServiceAccount (`Reviewer`); each service's pod is a directory holding its token and the CA and nothing else (`Pod`). Every user's call set read off the broker's trace (a session is named `user:<name>` there, a static user by its key; a call the table refuses fails the run, and so does a grant no call of a user the module drives used), foreign and credential-less publishes and calls outside a row refused, judged by the broker's log ([[XC-078]]); a pod presenting only its token over TLS verified against the CA, refused for another user's name, for a token no review authenticates, and with no token; and each service's own connection through `lakehouse.events.bus`: it publishes as itself under its envelope's id, leaves staged an event whose id another message holds, fails at once while the bus is cut and publishes again after, is not connected on a session whose key grants it no inbox of its own until the key's scope is changed in place, renews its session on the same client for three lengths while it publishes and pulls (nothing lost or doubled), connects again in-process once the signers return after a renewal they could not answer and after a session that ran out unrenewed while they were away, and loses its sessions when its key is withdrawn while another user keeps its own; each catalog replica's follow of CATALOG_CONTROL (`Bus.follow`: every event once and in order, read by sequence with no consumer on the bus), a message whose publisher gave it the headers of a bus status handed on like any other, the follow through an outage longer than nats-py's own reconnects, and the stream Job's declare and retire phases run with their rendered scripts and a nats CLI holding no creds file, its token presented as `--user` with the connection name `admin`, on a bus laid out as the previous revision left it, each under the grants the render issues ([[XC-199]]); after the run no file a pod was given and no environment a service ran in holds a seed, a user JWT or a token; and `tests/e2e-py/test_two_workers_share_the_queue_and_a_dead_ones_task_goes_to_the_other.py` (the same marker and rig): maintenance's `Worker` on the queue the chart's stream Job declares, as `maintenance-worker` presenting its pod's token, two replicas sharing a burst, a SIGKILLed replica's task moving to the other after a shortened ack wait, a follow-up waiting while its table is held, and puts of one table's task or follow-up racing, which a copied stream refuses with another code than a put after another (`nats_auth_rig.Broker`), a worker holding a pass's task across two sessions on the same client, each renewed in time or run out, and one whose renewal the signers cannot answer saying so once and going on (the rig stops and starts its signers, `Signers`), and its commit lane on `maintenance-arrival` settling each announcement the catalog published (`Worker.run_arrivals` over `maintenance.services.arrival.Arrivals`, which no offline test drives) ([[LH-494]]). The lane carries the Postgres install at `.localbin/postgres`, as the rustfs-provisioning lane does, because the worker's store-event and commit lanes read which table holds a key from the table rows of the catalog's database (`StoreEvents` and `Arrivals` take `database=`), so the worker test seeds rows in a database of its own; a read that database does not answer is staged by taking it away (`tests.seeding.take_away`, `give_back`) |
| CI: `e2e-stack` (= `make e2e-ci`; CI runs it for each push as two jobs side by side, `E2E_SESSIONS=lane` and `E2E_SESSIONS=phase1`, each on a stack of its own, and `e2e-stack` reports both; at night `E2E_SESSIONS=cleanup` runs the marker of that name alone, which waits fifteen minutes for a superseded version to expire) | against a stack the lane brings up with no client, three sessions under `--require-live`: every `tests/e2e-py` module carrying none of the markers the lane leaves out and then the console in a browser (`frontend/console/playwright.live.config.ts`), then Phase 1's acceptance (`-m phase1 --chaos --keep-drive`), then its soak at once (`-m soak`); no client is installed (XC-183) |
| `make e2e-release VERSION=<release> CHARTS=oci://<registry>/charts` | the e2e-stack lane's Phase 1 sessions (`-m phase1 --chaos --keep-drive`, then the soak) on a kind stack installed from a PUBLISHED release's three charts, each image fetched from the release's registry by the digest its chart pins and side-loaded (`scripts/dagger-image.sh --from`); nothing is built. Run by hand on a release candidate, in no CI job |
| `make fga-test` (part of `make check`)            | the OpenFGA model's own `.fga.yaml` suite                                                                         |
| `make e2e-<suite>`, `make e2e-live`               | `tests/e2e-py` against a stack already deployed, every target under `--require-live` (a skip fails it, and a module waits for its target with `liveness.skip_unless_live` before calling it absent): one marker at the addresses you pass, or, through `scripts/e2e_live.sh`, every module but the `nats_auth` and `rustfs_provisioning` ones (their rigs are their lanes') and the `cleanup` one (it waits fifteen minutes) against the k3s release |

A failure that appears under `make test` and not under `check-fast` points at a test that depends on
sharing a worker with the rest of its file.

### What the root `conftest.py` already does

Don't redo any of it in a suite. At import, before collection builds any app, the root `conftest.py`:

- strips the OTLP endpoint, header and protocol variables a harness injects (Dagger sets
  `OTEL_EXPORTER_OTLP_ENDPOINT` for its own telemetry), and strips them again once per session;
- sets `RASK_INSECURE_ALLOW_UNAUTHENTICATED=true` with `setdefault`, so an app builds with auth off unless a test
  turns it on. A test of that guard removes the variable with `monkeypatch.delenv` or passes the value to the guard
  directly.

On request the root `conftest.py` also serves the identity and authorization plane for real: `sa_issuer` and
`dex_issuer` (loopback issuers that mint tokens), `openfga` (the pinned OpenFGA server in memory, one per xdist worker,
failing the test when the binary is missing) and `openfga_store` (a fresh store on it holding the bundled model, with
`write()` for seeding tuples as the catalog's declaration does), `postgres` (the development fixture's pinned Postgres, on ICU's `en-US-u-ka-shifted` collation as a deployed database orders text (not C), one
per xdist worker on a loopback port, failing the test when `.localbin/postgres` is missing; the plugin `tests/postgres_fixtures.py` over `tests/postgres_server.py`)
and `postgres_database` (a database of the test's own, cloned from the worker's template, which the development fixture's
own `provision.sql` and the revisions build: the three base roles nobody logs in as and the issuer, as the platform's DBA
provisions them, and the schema migrated by the migration Job's own `catalog.core.schema.migrate`; dropped when the test
passes and kept, named in the report, when it fails). Every database credential is issued and revoked as the store's
database engine does it, logged in as the issuer, each statement set in one transaction (`tests.database_credentials`;
a revocation the server refuses changes nothing and answers `False`): `issue_credential(base)` issues one on the test's
database and revokes what is left at teardown, and `catalog_credential` is the catalog's. `catalog_database`, autouse in
the catalog, integration and maintenance suites, points the `RASK_DATABASE_*` environment a catalog app reads at that
database on `catalog_credential`, acting as the catalog's base role, with a pool of ONE connection and a 2 s acquire
timeout, and no relay of events owed on the catalog's timer (a test ticks it itself; one of the timer asks for `relay_on_its_timer`): a missing GRANT, or a request path that takes a second connection while its transaction holds the first, fails
offline; a test that sends two requests at once sets `RASK_DATABASE_POOL_SIZE` itself. `maintenance_database` is
maintenance's pool on the same database, acting as `rask_maintenance` on a credential of its own, running on an event
loop of its own thread, so a pass the test runs on its thread reads its policy through it as the worker's does
(`Database.read_blocking`). `catalog_pool` is the catalog's pool built the same way, for a test that drives a door's
service without a request, whose commit judges the contract it keeps through it; `tests.postgres_fixtures.opened_pool`
opens either for a module-scoped fixture, and two of them under application names of their own are two replicas
(`services/catalog/tests/test_a_refs_commit_turn_is_held_by_one_commit_across_replicas.py`; `pool_size` for a pool of more
than one connection). What a pool exports (its connections, its waits, when its
credential was issued and the refresh it is renewed at) is read through `pool_metrics`, the plugin `tests/pool_metrics.py`:
the pools' instruments made on a meter provider of the test's own, read by pool name with `exported_pools`. A
row a test arranges is written as the server's superuser (`tests.seeding.put_policy`, `read_policy`); a trashed
object is its `rask.governed_objects` row, seeded and read the same way (`put_trash`, `age_trash` to move its drop,
deadline and owed step into the past, `read_trash`, `trashed`, `end_trash`, `refile_trash`), and so is a table's row, which
holds its location (`put_table(url, uuid, name=, location=, laid_out=, **columns)`, `put_data_directory`, `owe_table_step`,
`age_table_step` to move a name step past the lease, `owed_tables`, `table_at`, `read_table`, `tables`); a table a test
writes straight to pylance is resolved for a door after its row is seeded (`tests.door_tables.held_and_resolved`). The
step a stopped request left owed, a drop's or a name step's, is settled by running the catalog's tick,
`client.portal.call(owed_steps.tick, Tick(app, get_settings()))`, which runs `name_steps.tick` too; a fault of the
database is staged on it as an operator would (a revoked grant, `ALTER DATABASE ... ALLOW_CONNECTIONS false` from the
server's own database, `tests.seeding.take_away` / `give_back`). A test opening a pool of its own builds its settings
with `tests.postgres_fixtures.pool_settings`. A setting a test puts on the
catalog's role goes on the credential (`ALTER ROLE <catalog_credential.username> IN DATABASE ...`), and
`pg_stat_activity.usename` names the credential too: a role's settings apply at login, not to the base role the session
then acts as. A race between two requests is staged on the database, never with sleeps: the test holds a lock on its own
connection (`LOCK TABLE rask.<table> IN SHARE MODE`), sends both requests from two threads with a pool of two, waits until
`pg_stat_activity` shows both of the catalog's sessions waiting on a lock (`tests/catalog_sessions.py`,
`until_waiting_on_a_lock`, which names them by `catalog.core.config.DATABASE_APPLICATION_NAME`), then commits and asserts both answers
(`services/catalog/tests/test_a_departed_principal_holds_no_grant.py`, `test_two_offboardings_at_once_record_one_deletion`).
The governed catalog with `root` its estate admin and a control-emitter double is the catalog conftest's `administered`.
An outage of the catalog's database is a server of the test's own that the test stops (`stoppable_catalog_database`, which
points a catalog built after it at a database there and returns the server, whose `stop()` is a fast shutdown, never
started again; `services/catalog/tests/test_an_outage_of_the_catalogs_database_is_answered_and_named.py`): the worker's
shared server is never stopped. A test of the schema command itself (two migrations at once, a
schema behind or ahead) stages the schema it needs on the test's own database as the server's superuser (`DROP SCHEMA
rask CASCADE`, a stamped revision) and runs the command on a migrator credential `issue_credential` issued, handed to it
as files (`services/catalog/tests/test_the_release_migrates_the_catalogs_schema_once.py`); the store's issue of the
Job's own is driven through `secret_store` (`SecretStoreDouble.issue`, and `revoke_self` for the login's end). `secret_store` configures the test's process for a
secret store as the chart's env does and answers the store's HTTP API in the shapes measured on the development OpenBao:
the login, each secret a test has it hold, and a token's question about itself (`lookup`), which a test answers 403 to
have the store drop the token (`tests/secret_store_double.py`; `references/fixtures.md` § A service app). Read a
route's `call_count` while its router answers: stopping a respx router rolls back the calls of every route it held when
it started.

It fails a test during which an audit record did not fit its action's model (`off_schema_audit_records`, autouse; a test
that emits one on purpose takes the fixture, asserts on it and clears it).

It also guards the process-global state a test can leave behind. It makes bare
`@respx.mock` strict (`assert_all_called`; a test whose unused routes are the point takes the
`respx_allows_unused_routes` fixture), and around every test, as autouse fixtures, it writes the projected
service-account token files the catalog's doors read and the one a process logs in to its secret store
with, and sets `LANCE_AUTO_MIGRATION` to `false` as every app build does for its process (`lakehouse.service_app.factory`),
restoring it after. A new fixture guarding such state goes there too, so every suite in the repository gets it. What a
service's start builds (the process's own threads, its pool with the commit-turn seats and watches kept for it, its secret-store session, its
OpenFGA client and that client's circuit, the base judge a door is built with) is the start's, never the process's, so
a test that builds such a piece without a start takes the fixture that builds one for it: `own_threads` (a
`ThreadSet`) or `secret_session`, and a door's table built without a request takes `tests.door_tables.record_judge`.
The store-session cache (`lakehouse.storage.store_session.SESSIONS`) is the process's by design, one session per
identity whichever start keeps it; a test that drives its expiry replaces it with one on its own clock. The
repository root is on the import path through pytest's own `pythonpath` setting, so a helper the suites share
(`tests.secret_store_double`, `tests.bus_double`, `tests.loopback`) resolves under one name from every member's tests and
from the root conftest.

## What stands in for what

| Collaborator                  | In a test                                                                                                   |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------- |
| A service app                 | the real app under `with TestClient(app)`, set up per the service's settings shape: `references/fixtures.md` § A service app |
| Lance / lance-namespace       | real pylance on `tmp_path`: `tests/integration/conftest.py::real_ns_client`, `services/maintenance/tests/test_orphan_files.py::_overlay_dataset`. The `MagicMock(spec=LanceNamespace)` behind `::client` cannot see what Lance writes (a table landed at the wrong file version passes), so it serves only routing and error-mapping claims |
| S3 through boto3 / `lakehouse.storage` | moto `mock_aws()`                                                                                           |
| S3 read by pylance or pyarrow | a moto server, the root conftest's `moto_url` (one per module): `mock_aws()` patches botocore, which the native Lance and Arrow clients never go through |
| Outbound HTTPX                | `respx` (`services/maintenance/tests/test_a_table_the_catalog_does_not_govern_is_left_alone.py`)            |
| NATS JetStream                | a real broker through Dagger (`references/fixtures.md` § NATS); the `nats-auth` lane brings its own, with its signers and a TokenReview of its own (`tests/e2e-py/nats_auth_rig.py`) |
| A service's connection to the bus, when what it publishes, or what it does with a delivery, is the claim | `tests.bus_double.BusDouble`, held by the service's lifespan through `session_holding` in place of `lakehouse.events.bus.bus_session`: each publish still passes `publish_event` (its size guard, trace and timeout) and is kept in `.sent`; `failing=` is a bus that does not take it, and `down` a connection that is away. It also hands a followed message to the service's own handling, run on the service's loop (`client.portal.call(...)` under a `TestClient`): `await bus.broadcast(subject, envelope)` hands it to the service's follow of that subject and raises what the handling raises, and `bus.take` / `bus.read` are the stream a reader pages. What a broker does with a connection (its permission table, a session it ends, a duplicate it stores once) is the seam's own tests' and the `nats-auth` lane's |
| A collaborator a door asks, when what it asks is the claim | the shared doubles, each method with the real one's signature: `tests.control_emitter_double` (the control emitter), `tests.lineage_emitter_double` (the catalog's lineage emitter; the real one, `catalog.services.owed_lineage.BusEmitter`, owes each announcement as a row of the app's database through an `owed_publisher.OwedPublisher` and is built with a `LineageWiring`, so a test that puts it on a `BusDouble` builds both on `app.state.database` once the lifespan has run), `tests.vendor_double` (the credential vendor). A person a door is handed: `tests.callers.person`. The catalog's `Settings` with test values: `tests.catalog_settings`. A store's failed answer: `tests.store_answers.answered` |
| A timer's tick, when what one tick does is the claim | no route and no clock: under `with TestClient(app) as client:` call the tick on the app's loop, the catalog's as `client.portal.call(module.tick, Tick(app, settings, clock=..., control=...))` (`catalog.api.ticks.Tick`; `clock` judges a due time, `control` is the emitter it announces on). Whether one replica claims a window is the timer's own test's claim (`services/catalog/tests/test_a_timer_runs_once_per_window_on_one_replica_at_a_time.py`). A door stopped after its change, for the relay of events owed to judge, is stopped at `catalog.api.announcing.Filing.send` (or `.sent` for a row-backed door) and its `intended` rows aged past the lease as the superuser (`services/catalog/tests/announcement_filings.py`, `age_filings`), as `services/catalog/tests/test_a_door_that_stopped_after_its_change_is_announced_by_the_relay.py` does |
| OpenFGA, authz not the claim  | `RASK_FGA_ENABLED` / `RASK_OIDC_ENABLED` left at their default, off; with FGA off the checker allows everything. Where a route needs a named subject, override the catalog's `authenticate` (`catalog.api.security`); where it needs a decision, the catalog's `get_fga_client` (`catalog.api.dependencies`) |
| OpenFGA, authz is the claim   | a real OpenFGA in the offline suite: root `conftest.py::openfga_store`, a store of the test's own on the pinned server, and for the catalog `services/catalog/tests/conftest.py::governed_catalog` (`references/fixtures.md` § The catalog with authorization on). Beyond one service: the model's `.fga.yaml` suite (`make fga-test`), a real Dex and OpenFGA via `dagger call governance-chain`, or on a deployed estate criterion 2's principal × door matrix (`tests/e2e-py/test_the_catalog_is_correct.py`). A live leg that is refused asserts through `tests/e2e-py/refusals.py::assert_refused`: the status and the spec code (`lance_namespace.ErrorCode`), what the door could change read before and after, and no name in the body the caller did not send. Fake the client only for a transport or fail-closed leg |
| The chart                     | `tests/chart/chart_render.py`: `references/fixtures.md` § The chart                                          |

## Properties, protocols and flakes in rask

- **Property tests** (`writing-python` → `references/testing.md` § Property tests) fit four seams: a name's rule
  (`catalog.core.identifiers.require_names`) and the request path's decoding (`catalog.api.path_reading`), a location's
  spellings (`lakehouse.lancekit.base_refs`: `normalise`, `decoded_path`), and the manifest wire's round trip
  (`lakehouse.lancekit.manifest_wire`: `encode_varint`, `read_varint`), each carrying a pair (#914). hypothesis is a dev
  dependency; `make test` runs its default profile, whose random inputs find new failures, and `dagger call test` its
  `ci` profile (`--hypothesis-profile=ci`: derandomized, no example database), since that container sets no `CI`. A
  generator draws part of its alphabet from the characters the rule is about (a space, `+`, `%`): drawn from the whole
  of Unicode, 100 examples rarely hold a plain space, and a property stayed green on a rule that refused one.
- **Protocols to model-check** (`testing-python` → `references/protocols.md`), each a claim on a row that expires and
  is taken over: a project's or warehouse's delete (`catalog.services.delete_runs`: `LEASE`, `free_for_another`), a
  request's owed steps (`catalog.services.request_lease.LEASE`, settled by the `catalog-owed-steps` timer,
  `catalog.api.owed_steps`), a namespace drop's fence (`catalog.services.namespace_fences`) and the drift repair's claim
  (`catalog.services.namespace_judgements`). The warehouse delete's is modelled:
  `services/catalog/tests/test_a_warehouse_delete_runs_alone_however_its_attempts_interleave.py`, a
  `RuleBasedStateMachine` over the real door that parks each delete at its renew. The others have none. A machine is
  proven by breaking the protocol, never by passing: patch each guard away and see it red, and count that the runs reach
  the sequence (a patch that never applies and a sequence never reached both read as green). It runs without
  hypothesis's shrink phase, which replays whole estates past the lane's 300 s per-test ceiling.
- **Flakes** (`testing-python` § Flakes): look first at the `time.sleep` calls left in the offline suites, 40 in 31
  files (measured 2026-12-22: `grep -rn "time.sleep" --include=*.py services/*/tests packages/*/tests tests/integration
  tests/unit`), most in `services/catalog/tests/test_a_stock_client_commits_every_operation_through_version_create.py`
  (5) and `services/maintenance/tests/test_the_worker_is_a_process_of_its_own.py` (3).

## Skips and prose

- **Skips not to copy**: `pytest.skip("helm not available")` in `chart_render.render_text` and every
  file `git grep -l 'helm not available'` lists. CI provides helm,
  so the skip only hides the test on a developer box.
- **Shapes not to copy**: a test that reads the Makefile, `pyproject.toml`, source or prose instead of running
  code (measured 2026-11-06: no test under `tests/`, `packages/*/tests` or `services/*/tests` imports `ast`). Don't write a new test in that shape: a code-shape rule goes to ruff or an import-linter contract, and a behaviour claim
  drives the code.
- **Test docstrings and comments follow CLAUDE.md's comment rule**: rationale and provenance, never
  history. The `comment-history-gate` prek hook checks staged lines; `make comment-gate` checks the
  worktree; CI's `ms-comment-gate` (`dagger call comment-gate`) checks the lines a push or pull request adds.

## References

- `references/fixtures.md`: for each fixture (a service app, real pylance, a moto server for pylance, a
  live uvicorn, NATS through Dagger, the chart), the file to copy from and the parts it
  relies on.
