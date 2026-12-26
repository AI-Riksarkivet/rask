package main

import (
	"context"
	"strconv"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

const (
	openfgaImage  = "openfga/openfga:v1.23.1"
	dexImage      = "ghcr.io/dexidp/dex:v2.46.1"
	fgaPostgresIm = "postgres:19-alpine"
)

const (
	// laneConnectors maps the lane Dex's one connector, its password database, to the idp id laneIDP, which prefixes a
	// person's principal.
	laneConnectors = `{"local":"dex"}`
	laneIDP        = "dex"
)

// governedStack is the platform the governance chain's catalog runs on: an object store with the catalog's
// bucket, the catalog's database, OpenFGA on its own Postgres, and Dex.
//
// Dagger stops a service once no running exec binds it, so a finished bootstrap stops the service it wrote to. Every
// service with state therefore keeps it on a cache volume; without one the bucket or the OpenFGA tables are gone by the
// next step, which reads as `NoSuchBucket` or a 500 from `/healthz`. A binding also has no "after this one-shot
// completed", so each one-shot is forced to finish with `Sync`.
type governedStack struct {
	Store   *dagger.Service
	OpenFGA *dagger.Service
	Dex     *dagger.Service
	// Database is the catalog's own database, provisioned and migrated as a release does it.
	Database *catalogDatabase
	// StoreToken is the catalog's ServiceAccount token the store's STS exchanges (`laneIdentity`).
	StoreToken *dagger.File
}

// runToken makes every volume in a run unique to that run. A volume shared between runs keeps what the last run created,
// so `create` answers 409 where the test expects 200, and a bootstrap that cleared it would run once and then be answered
// from Dagger's cache.
func runToken() string {
	return strconv.FormatInt(time.Now().UnixNano(), 36)
}

func (m *Rask) governedStack(ctx context.Context, src *dagger.Directory) (*governedStack, error) {
	run := runToken()
	identity := m.laneIdentity(src)
	store := trustingLaneIssuer(dag.Container().
		From(rustfsImage).
		WithEnvVariable("RUSTFS_ACCESS_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_SECRET_KEY", "rustfsadmin").
		WithEnvVariable("RUSTFS_ADDRESS", ":9000").
		WithMountedCache("/data", dag.CacheVolume("rask-governed-store-"+run), dagger.ContainerWithMountedCacheOpts{Owner: rustfsUser}).
		WithExposedPort(9000), identity.Issuer).
		AsService()

	if err := m.provisionLaneStore(ctx, src, store, "store"); err != nil {
		return nil, err
	}

	const fgaDSN = "postgres://openfga:openfga@fga-postgres:5432/openfga?sslmode=disable"
	fgaPostgres := dag.Container().
		From(fgaPostgresIm).
		WithEnvVariable("POSTGRES_USER", "openfga").
		WithEnvVariable("POSTGRES_PASSWORD", "openfga").
		WithEnvVariable("POSTGRES_DB", "openfga").
		WithEnvVariable("POSTGRES_HOST_AUTH_METHOD", "trust").
		// From Postgres 18 the image refuses to start with a mount at /var/lib/postgresql/data.
		WithMountedCache("/var/lib/postgresql", dag.CacheVolume("rask-governed-fga-pg-"+run)).
		WithExposedPort(5432).
		WithDefaultArgs([]string{"docker-entrypoint.sh", "postgres"}).
		AsService()

	// The OpenFGA image has no shell, so the wait for Postgres is a step of its own.
	if _, err := dag.Container().
		From(fgaPostgresIm).
		WithServiceBinding("fga-postgres", fgaPostgres).
		WithExec([]string{"sh", "-c", "until pg_isready -h fga-postgres -U openfga; do sleep 1; done"}).
		Sync(ctx); err != nil {
		return nil, err
	}

	// Without `migrate`, `run` starts and the first authorization call fails on absent tables.
	if _, err := dag.Container().
		From(openfgaImage).
		WithServiceBinding("fga-postgres", fgaPostgres).
		WithEnvVariable("OPENFGA_DATASTORE_ENGINE", "postgres").
		WithEnvVariable("OPENFGA_DATASTORE_URI", fgaDSN).
		WithExec([]string{"/openfga", "migrate"}).
		Sync(ctx); err != nil {
		return nil, err
	}

	openfga := dag.Container().
		From(openfgaImage).
		WithServiceBinding("fga-postgres", fgaPostgres).
		WithEnvVariable("OPENFGA_DATASTORE_ENGINE", "postgres").
		WithEnvVariable("OPENFGA_DATASTORE_URI", fgaDSN).
		WithEnvVariable("OPENFGA_LOG_FORMAT", "json").
		WithExposedPort(8080).
		WithDefaultArgs([]string{"/openfga", "run"}).
		AsService()

	dexConfig, err := src.File(".docker/dex.config.yaml").Contents(ctx)
	if err != nil {
		return nil, err
	}
	if !strings.HasSuffix(dexConfig, "\n") {
		dexConfig += "\n"
	}
	dex := dag.Container().
		From(dexImage).
		WithNewFile("/etc/dex/config.yaml", dexConfig).
		WithExposedPort(5556).
		WithDefaultArgs([]string{"dex", "serve", "/etc/dex/config.yaml"}).
		AsService()

	database, err := m.catalogDatabase(ctx, src)
	if err != nil {
		return nil, err
	}

	return &governedStack{Store: store, OpenFGA: openfga, Dex: dex, Database: database, StoreToken: identity.CatalogToken}, nil
}

// The lane's bus, and the two streams the catalog publishes to, as chart/templates/nats-stream-job.yaml declares them.
const (
	laneBusURL        = "nats://bus:4222"
	laneBusTokenPath  = "/var/run/rask/bus-token"
	laneLineageStream = `{"name":"LINEAGE","subjects":["lineage.events.>"],"retention":"limits","max_consumers":-1,"max_msgs":-1,"max_bytes":-1,"max_msgs_per_subject":-1,"max_msg_size":-1,"max_age":86400000000000,"storage":"file","discard":"old","num_replicas":1,"duplicate_window":120000000000,"deny_delete":true,"deny_purge":true,"allow_rollup_hdrs":false,"allow_direct":true}`
	laneControlStream = `{"name":"CATALOG_CONTROL","subjects":["catalog.control.>"],"retention":"limits","max_consumers":-1,"max_msgs":-1,"max_bytes":-1,"max_msgs_per_subject":-1,"max_msg_size":-1,"max_age":86400000000000,"storage":"file","discard":"old","num_replicas":1,"duplicate_window":120000000000,"deny_delete":true,"deny_purge":true,"allow_rollup_hdrs":false,"allow_direct":true}`
)

// laneBus is a started NATS JetStream server holding both streams. It admits every connection; NatsAuth checks the
// permissions.
func (m *Rask) laneBus(ctx context.Context) (*dagger.Service, error) {
	bus, err := dag.Container().
		From(natsImage).
		WithExposedPort(4222).
		WithDefaultArgs([]string{"nats-server", "-js"}).
		AsService().
		Start(ctx)
	if err != nil {
		return nil, err
	}
	_, err = dag.Container().
		From(natsBoxImage).
		WithServiceBinding("bus", bus).
		// Without a value of this run's, the engine answers the declare from its cache and the new bus holds no stream.
		WithEnvVariable("RASK_LANE_RUN", runToken()).
		WithNewFile("/tmp/stream.json", laneLineageStream).
		WithNewFile("/tmp/control.json", laneControlStream).
		WithExec([]string{"nats", "--server", laneBusURL, "stream", "add", "--config", "/tmp/stream.json"}).
		WithExec([]string{"nats", "--server", laneBusURL, "stream", "add", "--config", "/tmp/control.json"}).
		Sync(ctx)
	if err != nil {
		return nil, err
	}
	return bus, nil
}

// onLaneBus connects `ctr` to the lane's bus as `user`, with a token this bus does not read.
func onLaneBus(ctr *dagger.Container, bus *dagger.Service, user string) *dagger.Container {
	return ctr.
		WithServiceBinding("bus", bus).
		WithNewFile(laneBusTokenPath, "lane").
		WithEnvVariable("RASK_BUS_URL", laneBusURL).
		WithEnvVariable("RASK_BUS_USER", user).
		WithEnvVariable("RASK_BUS_TOKEN_FILE", laneBusTokenPath)
}

// catalogService builds the REST catalog from its own dockerfile and points it at a governed stack: its database, OIDC
// against the stack's Dex, OpenFGA enforced, and every committed write announced on `bus`. Without
// `LANCE_LINEAGE_EMIT_ENABLED` the catalog announces nothing and the provenance assertions fail.
func (m *Rask) catalogService(src *dagger.Directory, stack *governedStack, bus *dagger.Service) *dagger.Service {
	return m.catalogContainer(src, stack, bus).AsService()
}

// catalogContainer is catalogService's container before it starts, for a lane that configures the catalog further.
func (m *Rask) catalogContainer(src *dagger.Directory, stack *governedStack, bus *dagger.Service) *dagger.Container {
	return withLaneStoreSession(stack.Database.attach(onLaneBus(m.Image(src, "rest-catalog", "", "", "", nil, ""), bus, "catalog")).
		WithServiceBinding("store", stack.Store), stack.StoreToken, "store").
		WithEnvVariable("LANCE_REST_IMPL", "dir").
		WithEnvVariable("LANCE_REST_ROOT", "s3://lance-catalog").
		WithEnvVariable("LANCE_S3_ENDPOINT", "http://store:9000").
		WithEnvVariable("LANCE_S3_REGION", "us-east-1").
		WithEnvVariable("LANCE_S3_ALLOW_HTTP", "true").
		WithEnvVariable("LANCE_S3_VIRTUAL_HOSTED", "false").
		WithServiceBinding("dex", stack.Dex).
		WithServiceBinding("openfga", stack.OpenFGA).
		WithEnvVariable("RASK_OIDC_ENABLED", "true").
		WithEnvVariable("RASK_OIDC_ISSUER", "http://dex:5556/dex").
		WithEnvVariable("RASK_OIDC_AUDIENCE", "rask-lakehouse").
		WithEnvVariable("RASK_OIDC_IDP_ID", laneIDP).
		WithEnvVariable("RASK_OIDC_CONNECTORS", laneConnectors).
		// The lane's Dex serves plain HTTP. Never set this on a deployed catalog.
		WithEnvVariable("RASK_OIDC_ALLOW_INSECURE", "true").
		WithEnvVariable("RASK_FGA_ENABLED", "true").
		WithEnvVariable("RASK_FGA_API_URL", "http://openfga:8080").
		WithEnvVariable("LANCE_LINEAGE_EMIT_ENABLED", "true").
		WithExposedPort(2333)
}

// GovernanceChain checks authorization, who a write is recorded under, and derivation lineage end to end, with id_tokens
// a real Dex issues (tests/e2e-py/test_governance_e2e.py).
func (m *Rask) GovernanceChain(
	ctx context.Context,
	// +defaultPath="/"
	// +optional
	src *dagger.Directory,
	// Run the narrated demo (scripts/governance_demo.py) instead of the assertions.
	// +optional
	demo bool,
) (string, error) {
	stack, err := m.governedStack(ctx, src)
	if err != nil {
		return "", err
	}
	// Dex keeps its signing keys in memory, so one that stops between two steps comes back with new keys and the catalog
	// refuses the tokens minted before. Started here, it runs until the session ends.
	if stack.Dex, err = stack.Dex.Start(ctx); err != nil {
		return "", err
	}
	bus, err := m.laneBus(ctx)
	if err != nil {
		return "", err
	}
	catalog := m.catalogService(src, stack, bus)

	return m.base(src).
		WithServiceBinding("catalog", catalog).
		WithServiceBinding("dex", stack.Dex).
		WithServiceBinding("openfga", stack.OpenFGA).
		WithEnvVariable("LANCE_E2E_AUTH_SERVER", "http://catalog:2333").
		WithEnvVariable("LANCE_E2E_DEX", "http://dex:5556/dex").
		// This Dex knows only alice and bob; the suite's default outsider could not sign in here.
		WithEnvVariable("LANCE_E2E_OUTSIDER", "bob@example.com").
		// The rename test reads the raw tuples from OpenFGA, to find one left on the old name.
		WithEnvVariable("LANCE_E2E_FGA", "http://openfga:8080").
		// An open port is not enough: the catalog accepts connections before it is ready to answer.
		WithExec([]string{"sh", "-c", `
for i in $(seq 1 90); do
  python -c "import urllib.request,sys; urllib.request.urlopen('http://catalog:2333/livez',timeout=2)" 2>/dev/null && exit 0
  sleep 2
done
echo "the catalog never became live"; exit 1`}).
		// Alice owns the estate here, as the chart's bootstrap hook seeds an owner on a release. The catalog creates the
		// OpenFGA store at boot, so this comes after the wait.
		WithExec([]string{"sh", "-c", "uv run --no-sync python scripts/lane_estate_owner.py " + laneIDP + "~alice"}).
		With(func(c *dagger.Container) *dagger.Container {
			if demo {
				return c.WithExec([]string{"sh", "-c", "uv run --no-sync python scripts/governance_demo.py"})
			}
			// `--require-live` fails the lane on a skipped test.
			return c.WithExec([]string{"sh", "-c", "uv run --no-sync pytest tests/e2e-py/test_governance_e2e.py -v -rs --require-live"})
		}).
		Stdout(ctx)
}
