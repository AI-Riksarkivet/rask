package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"

	"dagger/rask/internal/dagger"
)

// rustfsImage is the object store of the lanes, the development fixture's pin (deploy/fixtures/rustfs/chart/values.yaml).
// A pin must take pyarrow's multipart upload, which 1.0.0-alpha.60 refused with `XAmzContentSHA256Mismatch`.
const rustfsImage = "rustfs/rustfs:1.0.3@sha256:9ca9559533b537d10482fe923288b676ad08f92a7069d9a17327fbae3cab688b"

// rustfsUser is the image's own user, which must own a cache volume mounted at the data path, or the server stops at boot
// with `Permission denied (os error 13)`.
const rustfsUser = "rustfs"

// SmokeRustfs runs scripts/smoke_rustfs.py, `lakehouse.storage` configured by environment variables alone, against a
// RustFS service.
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
		WithEnvVariable("RASK_S3_INSECURE", "1").
		WithEnvVariable("RASK_SMOKE_BUCKET", "rask-rustfs-smoke").
		WithExec([]string{"uv", "run", "--no-sync", "python", "scripts/smoke_rustfs.py"}).
		Stdout(ctx)
}

// RustfsProvisioning runs the `rustfs_provisioning` tests, which need what moto does not enforce (policies, sessions,
// quotas, bucket events), against a RustFS service that takes its root pair from files, as the fixture's does.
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
	// RustFS 1.0.3 refuses a bucket's event configuration while it has no notify target.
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

	// The bucket-events test reads maintenance's canned policy off the chart's render.
	return withRenderableChart(m.base(src)).
		WithDirectory("/src/.localbin/postgres", postgres).
		WithServiceBinding("rustfs", store).
		WithMountedSecret("/run/secrets/rustfs/secret_key", rootSecret).
		WithEnvVariable("RASK_RUSTFS_PROVISIONING_ENDPOINT", "http://rustfs:9000").
		WithEnvVariable("RASK_RUSTFS_PROVISIONING_ROOT_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("RASK_RUSTFS_PROVISIONING_ROOT_SECRET_FILE", "/run/secrets/rustfs/secret_key").
		// `--require-live` fails the lane on a skipped test.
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

// RustfsLifecycle runs the catalog lifecycle e2e (tests/e2e-py/test_e2e.py) with its tables on a RustFS service.
func (m *Rask) RustfsLifecycle(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
) (string, error) {
	identity := m.laneIdentity(src)
	rustfs := laneRustfs(identity, "rask-rustfs-e2e-"+runToken())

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
		// `--require-live` fails the lane on a skipped test.
		WithExec([]string{"uv", "run", "--no-sync", "pytest", "tests/e2e-py/test_e2e.py", "-v", "-rs", "--require-live"}).
		Stdout(ctx)
}

// laneRustfs is a RustFS service trusting the lane's stand-in issuer, its data on the cache volume `volume`, without which
// the bucket is lost between two steps (governedStack). Name the volume with runToken.
func laneRustfs(identity laneIdentity, volume string) *dagger.Service {
	return trustingLaneIssuer(dag.Container().
		From(rustfsImage).
		WithEnvVariable("RUSTFS_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_SECRET_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_ADDRESS", ":9000").
		WithMountedCache("/data", dag.CacheVolume(volume), dagger.ContainerWithMountedCacheOpts{Owner: rustfsUser}).
		WithExposedPort(9000), identity.Issuer).
		AsService()
}

// onLaneRustfs boots `catalog` with its tables on the lane's RustFS, on the session its token is exchanged for there,
// serving on 2333 with no authentication.
func onLaneRustfs(catalog *dagger.Container, rustfs *dagger.Service, identity laneIdentity) *dagger.Container {
	return withLaneStoreSession(catalog.WithServiceBinding("rustfs", rustfs), identity.CatalogToken, "rustfs").
		// These lanes send no tokens, and a catalog with no authentication configured refuses to boot without this.
		WithEnvVariable("RASK_INSECURE_ALLOW_UNAUTHENTICATED", "true").
		WithEnvVariable("LANCE_REST_IMPL", "dir").
		WithEnvVariable("LANCE_REST_ROOT", "s3://lance-catalog").
		WithEnvVariable("LANCE_S3_ENDPOINT", "http://rustfs:9000").
		WithEnvVariable("LANCE_S3_REGION", "us-east-1").
		WithEnvVariable("LANCE_S3_ALLOW_HTTP", "true").
		WithEnvVariable("LANCE_S3_VIRTUAL_HOSTED", "false").
		WithExposedPort(2333)
}
