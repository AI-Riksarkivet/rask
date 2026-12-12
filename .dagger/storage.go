package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"

	"dagger/rask/internal/dagger"
)

// rustfsImage is the S3-compatible backend the storage smoke, the RustFS lifecycle, the provisioning and the governed
// lanes run against: the development fixture's tag and digest (deploy/fixtures/rustfs/chart/values.yaml), so CI runs the
// server the estate runs. Pinned rather than `:latest`: a smoke test whose backend version changes underneath it cannot
// tell a rask regression from an upstream one. The pin must take a multipart upload from pyarrow, the writer of the
// catalog's record store (`lakehouse.records.record_store`): measured with pyarrow 25.0.0, 1.0.1 (2026-10-17) and
// 1.0.3 (2026-10-18) take it, and 1.0.0-alpha.60 answers its `UploadPart` with `XAmzContentSHA256Mismatch`, which stops
// the catalog's boot.
const rustfsImage = "rustfs/rustfs:1.0.3@sha256:9ca9559533b537d10482fe923288b676ad08f92a7069d9a17327fbae3cab688b"

// rustfsUser owns a cache volume mounted at the image's data path. The server runs as the image's own user (uid 10001
// in 1.0.3, `rustfs@1.0.3:Dockerfile:107-125`), and a volume mounted root-owned stops it at boot with `Permission denied
// (os error 13)` (measured 2026-10-18).
const rustfsUser = "rustfs"

// SmokeRustfs proves `lakehouse.storage` works against a REAL S3 backend rather than moto.
//
// It REPLACES three make targets — `rustfs-up`, `smoke-rustfs`, `rustfs-down` — and collapsing them
// is what makes the Dagger form strictly better rather than a trade. The old shape started a DETACHED
// container, ran a script against `localhost:9000`, and left the operator to remember the teardown;
// its `docker run` was one of the estate's last three, and the objection to converting it was that
// `as-service up` holds a terminal where `up -d` does not.
//
// That objection only applies to a two-step shape. As ONE function the service is bound for exactly
// the life of the exec: nothing is detached, nothing leaks if the smoke fails, no host port is taken
// (so it cannot collide with a `make dev-*` stack or a second developer), and there is no teardown to
// forget. `dagger call smoke-rustfs` is the whole thing.
//
// The credentials are env-driven on purpose — the estate's storage layer must swap
// RustFS, a platform's S3 and AWS with environment variables alone, and hard-coding them here would quietly test a
// narrower contract than the one `lakehouse.storage` promises.
func (m *Rask) SmokeRustfs(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	rustfs := dag.Container().
		From(rustfsImage).
		WithEnvVariable("RUSTFS_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_SECRET_KEY", "rustfsadmin").
		WithExposedPort(9000).
		AsService()

	return m.base(src).
		WithServiceBinding("rustfs", rustfs).
		WithEnvVariable("RASK_S3_ENDPOINT_URL", "http://rustfs:9000").
		WithEnvVariable("AWS_ACCESS_KEY_ID", "rustfsadmin").
		WithEnvVariable("AWS_SECRET_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("AWS_REGION", "us-east-1").
		WithEnvVariable("RASK_S3_INSECURE", "1").
		WithEnvVariable("RASK_SMOKE_BUCKET", "rask-rustfs-smoke").
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/smoke_rustfs.py"}).
		Stdout(ctx)
}

// RustfsProvisioning proves the store's IAM against a RustFS service bound to this one exec:
// tests/e2e-py/test_a_policy_the_store_refuses_fails_the_provisioning_hook.py runs `scripts/rustfs_admin.py` through the
// CLI the hook runs, and holds a policy the store refuses to failing the run and leaving the stored one; and
// tests/e2e-py/test_a_reclaim_session_deletes_one_tables_bytes_and_nothing_else.py runs maintenance's purge under a session minted
// with the policy the catalog builds for one trash record, which moto cannot enforce ([[XC-084]]); and
// tests/e2e-py/test_the_store_answers_maintenance_which_buckets_send_store_events.py reads buckets' event configuration
// under maintenance's rendered canned policy, as its hourly audit does; and
// tests/e2e-py/test_a_bucket_at_its_quota_refuses_a_write_in_words_the_lakehouse_reads.py sets a hard quota on a bucket
// and holds the store's refusal of a write past it to the words the lakehouse answers 507 for (ADR 0234), since moto
// enforces no quota.
//
// The suite's Postgres server is laid out where `make postgres` puts it (`.localbin/postgres` under the source), as Test
// lays it out: tests/e2e-py/test_maintenance_s3_e2e.py runs maintenance's real pass, which reads the policy that governs a
// table from the catalog's database.
//
//	dagger call rustfs-provisioning
//
// The store boots as the fixture boots it (deploy/fixtures/rustfs): the root pair from files through
// `RUSTFS_ACCESS_KEY_FILE` and `RUSTFS_SECRET_KEY_FILE`, never env, with a secret made for this run, which reaches the
// test only as the file the script reads.
func (m *Rask) RustfsProvisioning(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	raw := make([]byte, 20)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	rootSecret := dag.SetSecret("rustfs-provisioning-root-secret", hex.EncodeToString(raw))
	postgres, err := postgresInstall(ctx, src.File(postgresValues))
	if err != nil {
		return "", err
	}
	// A notify target, as the fixture names one, so the store takes a bucket's event configuration: RustFS 1.0.3 refuses
	// one while it has no target ("No notify targets configured", measured 2026-11-10).
	bus := dag.Container().From(natsImage).WithExposedPort(4222).AsService()
	store := dag.Container().
		From(rustfsImage).
		WithServiceBinding("bus", bus).
		WithNewFile("/run/secrets/rustfs/access_key", "rustfsadmin").
		WithMountedSecret("/run/secrets/rustfs/secret_key", rootSecret, dagger.ContainerWithMountedSecretOpts{Owner: rustfsUser}).
		WithEnvVariable("RUSTFS_ACCESS_KEY_FILE", "/run/secrets/rustfs/access_key").
		WithEnvVariable("RUSTFS_SECRET_KEY_FILE", "/run/secrets/rustfs/secret_key").
		WithEnvVariable("RUSTFS_NOTIFY_ENABLE", "true").
		WithEnvVariable("RUSTFS_NOTIFY_NATS_ENABLE_PRIMARY", "on").
		WithEnvVariable("RUSTFS_NOTIFY_NATS_ADDRESS_PRIMARY", "bus:4222").
		WithEnvVariable("RUSTFS_NOTIFY_NATS_SUBJECT_PRIMARY", "store.events").
		WithEnvVariable("RUSTFS_NOTIFY_NATS_QUEUE_DIR_PRIMARY", "/tmp/queue").
		WithExposedPort(9000).
		AsService()

	// The renderable chart: the bucket-events test reads maintenance's canned policy off the render.
	return withRenderableChart(m.base(src)).
		WithDirectory("/src/.localbin/postgres", postgres).
		WithServiceBinding("rustfs", store).
		WithMountedSecret("/run/secrets/rustfs/secret_key", rootSecret).
		WithEnvVariable("RASK_RUSTFS_PROVISIONING_ENDPOINT", "http://rustfs:9000").
		WithEnvVariable("RASK_RUSTFS_PROVISIONING_ROOT_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("RASK_RUSTFS_PROVISIONING_ROOT_SECRET_FILE", "/run/secrets/rustfs/secret_key").
		// `--require-live`: a skip in a lane that stood its store up is a test that ran nowhere, so it fails the lane.
		WithExec([]string{
			"uv", "run", "--no-sync", "pytest",
			"tests/e2e-py/test_a_policy_the_store_refuses_fails_the_provisioning_hook.py",
			"tests/e2e-py/test_a_reclaim_session_deletes_one_tables_bytes_and_nothing_else.py",
			"tests/e2e-py/test_the_storage_probe_finds_rustfs_refusing_a_writer_the_final_manifest.py",
			"tests/e2e-py/test_a_writers_session_rewrites_a_table_holding_external_blob_pointers.py",
			"tests/e2e-py/test_the_store_answers_maintenance_which_buckets_send_store_events.py",
			"tests/e2e-py/test_the_catalog_takes_only_a_bucket_marked_for_its_warehouse.py",
			"tests/e2e-py/test_maintenance_s3_e2e.py",
			"tests/e2e-py/test_a_bucket_at_its_quota_refuses_a_write_in_words_the_lakehouse_reads.py",
			"-m", "rustfs_provisioning", "-v", "-rs", "-p", "no:cacheprovider", "--timeout=300", "--timeout-method=thread", "--require-live",
		}).
		Stdout(ctx)
}

// RustfsLifecycle runs the catalog lifecycle e2e with the bytes on a RustFS service bound to this one exec,
// proving the catalog speaks plain S3 through `lakehouse.storage` rather than one store's dialect. The catalog keeps its
// own records in a database provisioned and migrated as a release does it (`catalogDatabase`).
//
// ORDERING IS THE INTERESTING PART, and it needs BOTH halves below. Dagger has no "after this one-shot
// completed" condition on a service binding, so `Sync` supplies the sequencing: the bootstrap is forced
// to finish before the catalog service is constructed.
//
// That alone is NOT enough, and the failure is worth knowing about because it looks like a catalog
// bug. Dagger services are reference-counted: `Sync` completing drops rustfs to zero references, so
// it stops and takes the bucket with it, and the catalog then starts a fresh empty one. The first
// run of this function died on `NoSuchBucket: Volume not found` from inside pylance. The cache volume
// on the service is what makes the bootstrap durable across that restart.
func (m *Rask) RustfsLifecycle(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	identity := m.laneIdentity(src)
	rustfs := laneRustfs(identity, "rask-rustfs-e2e-"+runToken())

	// The bucket and the catalog's canned policy, before anything reads them, as the chart's provisioning hook makes them.
	// `Sync` is what orders this against the catalog below.
	if err := m.provisionLaneStore(ctx, src, rustfs, "rustfs"); err != nil {
		return "", err
	}

	database, err := m.catalogDatabase(ctx, src)
	if err != nil {
		return "", err
	}

	catalog := onLaneRustfs(database.attach(m.Image(src, "rest-catalog", "", "", "", nil, "")), rustfs, identity).AsService()

	return m.base(src).
		WithServiceBinding("catalog", catalog).
		WithEnvVariable("LANCE_REST_E2E_URL", "http://catalog:2333").
		// `--require-live`: a skip in a lane that stood its stack up is a test that ran nowhere, so it fails the lane.
		WithExec([]string{"uv", "run", "--no-sync", "pytest", "tests/e2e-py/test_e2e.py", "-v", "-rs", "--require-live"}).
		Stdout(ctx)
}

// laneRustfs is a RustFS service trusting the lane's stand-in issuer, its data on the cache volume `volume`.
//
// A VOLUME, because Dagger services are REFERENCE-COUNTED and a lane uses this one more than once. The bootstrap creates
// the bucket, `Sync` forces it to finish, and finishing drops rustfs to zero references, so it STOPS. The catalog then
// starts a fresh one, and the first thing the lifecycle test saw was `NoSuchBucket: Volume not found`.
//
// PER-RUN rather than a fixed name: a shared volume leaks the estate forward, and the governance chain proved that is not
// theoretical: a namespace left by an earlier run made `create` answer 409 where the test expected 200, and dropping the
// bucket in the bootstrap did nothing, because Dagger caches that exec by its inputs and the command never changes. A
// fresh volume gives durability inside the run and isolation between runs.
func laneRustfs(identity laneIdentity, volume string) *dagger.Service {
	return trustingLaneIssuer(dag.Container().
		From(rustfsImage).
		WithEnvVariable("RUSTFS_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_SECRET_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_ADDRESS", ":9000").
		WithMountedCache("/data", dag.CacheVolume(volume), dagger.ContainerWithMountedCacheOpts{Owner: rustfsUser}).
		// NO `/data` argument. The image has no ENTRYPOINT to prepend it to, so passing it makes Dagger try to EXECUTE
		// `/data` (`exec /data: permission denied`); the image's own default is already right, the shape `SmokeRustfs`
		// above uses and proves.
		WithExposedPort(9000), identity.Issuer).
		AsService()
}

// onLaneRustfs boots `catalog` with its tables on the lane's RustFS, on the session its token is exchanged for there,
// serving on 2333 with no authentication.
func onLaneRustfs(catalog *dagger.Container, rustfs *dagger.Service, identity laneIdentity) *dagger.Container {
	return withLaneStoreSession(catalog.WithServiceBinding("rustfs", rustfs), identity.CatalogToken, "rustfs").
		// THE POSTURE, DECLARED. `assert_authentication_configured` refuses to boot on the AMBIGUITY between "open
		// because I meant it" and "open because nothing set it", so a lane that names neither never comes up: measured
		// 2026-09-24, the lifecycle lane died with `start ... (aliased as catalog): exit code: 3` and nothing but the
		// container log naming why. Open is what these lanes mean: they drive the catalog with no tokens, because what
		// is under test is the store and the schema beneath it.
		WithEnvVariable("RASK_INSECURE_ALLOW_UNAUTHENTICATED", "true").
		WithEnvVariable("LANCE_REST_IMPL", "dir").
		WithEnvVariable("LANCE_REST_ROOT", "s3://lance-catalog").
		WithEnvVariable("LANCE_S3_ENDPOINT", "http://rustfs:9000").
		WithEnvVariable("LANCE_S3_REGION", "us-east-1").
		WithEnvVariable("LANCE_S3_ALLOW_HTTP", "true").
		WithEnvVariable("LANCE_S3_VIRTUAL_HOSTED", "false").
		WithExposedPort(2333)
}
